"""Open DART API 클라이언트.

- 인증키는 환경변수 DART_API_KEY 에서만 읽는다. 파일·로그·캐시에 남기지 않는다.
- 응답 원본을 요청 파라미터(키 제외) 해시로 캐시해 같은 호출을 반복하지 않는다.
- 호출 간 최소 간격을 두고, 일시 오류만 제한 횟수로 재시도한다.
- 020(요청 제한 초과)은 재시도하지 않고 즉시 중단한다.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import time
import zipfile
from pathlib import Path

import httpx
from lxml import etree

from . import paths

BASE = "https://opendart.fss.or.kr/api"
KEY_ENV = "DART_API_KEY"
MIN_INTERVAL_SEC = 0.25
MAX_RETRIES = 3
RETRY_STATUS = {"800", "900"}
NO_DATA_STATUS = {"013", "014"}

log = logging.getLogger("fxpoc.dart")


class DartError(RuntimeError):
    def __init__(self, status: str, message: str):
        super().__init__(f"DART {status}: {message}")
        self.status = status


class DartQuotaExceeded(DartError):
    """020: 일일 한도 초과. 우회하지 않고 다음 날 재개한다."""


class DartClient:
    def __init__(self, cache_dir: Path | None = None):
        key = os.environ.get(KEY_ENV, "").strip()
        if not key:
            raise RuntimeError(
                f"환경변수 {KEY_ENV} 가 없습니다. opendart.fss.or.kr 에서 인증키를 발급받아 "
                "직접 환경변수로 설정하세요. 키를 채팅이나 파일에 붙여넣지 마세요."
            )
        self._key = key
        self._http = httpx.Client(timeout=60.0)
        self._last_call = 0.0
        self.cache_dir = paths.ensure(cache_dir or paths.RAW / "dart" / "api")
        self.calls = 0  # 캐시를 거치지 않은 실제 호출 수

    # -- 내부 -----------------------------------------------------------------
    def _cache_path(self, endpoint: str, params: dict, suffix: str) -> Path:
        digest = hashlib.sha256(
            json.dumps(params, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:20]
        return paths.ensure(self.cache_dir / endpoint) / f"{digest}{suffix}"

    def _get(self, endpoint_file: str, params: dict) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(1, MAX_RETRIES + 1):
            wait = MIN_INTERVAL_SEC - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()
            try:
                self.calls += 1
                resp = self._http.get(
                    f"{BASE}/{endpoint_file}", params={"crtfc_key": self._key, **params}
                )
                resp.raise_for_status()
                return resp
            except httpx.HTTPError as exc:
                # 예외 문자열에 URL(키 포함)이 들어갈 수 있어 유형만 기록한다
                last_exc = exc
                log.warning("%s 네트워크 오류(%s) %d/%d", endpoint_file, type(exc).__name__, attempt, MAX_RETRIES)
                time.sleep(2.0 * attempt)
        raise RuntimeError(f"{endpoint_file} 호출 실패: {type(last_exc).__name__}")

    # -- JSON API ---------------------------------------------------------------
    def get_json(self, endpoint: str, params: dict, use_cache: bool = True) -> dict:
        """status 000 은 본문을, 013/014 는 {'status': ..., 'list': []} 를 돌려준다."""
        cache = self._cache_path(endpoint, params, ".json")
        if use_cache and cache.exists():
            return json.loads(cache.read_text(encoding="utf-8"))
        for attempt in range(1, MAX_RETRIES + 1):
            body = self._get(f"{endpoint}.json", params).json()
            status = str(body.get("status", ""))
            if status == "000" or status in NO_DATA_STATUS:
                body.setdefault("list", [])
                cache.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
                log.info("%s %s status=%s", endpoint, params, status)
                return body
            if status == "020":
                raise DartQuotaExceeded(status, body.get("message", ""))
            if status in RETRY_STATUS and attempt < MAX_RETRIES:
                time.sleep(5.0 * attempt)
                continue
            raise DartError(status, body.get("message", ""))
        raise AssertionError("unreachable")

    # -- 바이너리(ZIP) API --------------------------------------------------------
    def get_zip(self, endpoint: str, params: dict, use_cache: bool = True) -> Path | None:
        """ZIP 을 캐시에 저장하고 경로를 돌려준다. 자료가 없으면 None."""
        cache = self._cache_path(endpoint, params, ".zip")
        missing = cache.with_suffix(".missing.json")
        if use_cache and cache.exists():
            return cache
        if use_cache and missing.exists():
            return None
        resp = self._get(f"{endpoint}.xml", params)
        content = resp.content
        if content[:2] == b"PK":
            cache.write_bytes(content)
            log.info("%s %s zip=%d bytes", endpoint, params, len(content))
            return cache
        # ZIP 이 아니면 오류 XML 이다
        root = etree.fromstring(content)
        status = (root.findtext("status") or "").strip()
        message = (root.findtext("message") or "").strip()
        if status in NO_DATA_STATUS:
            missing.write_text(json.dumps({"status": status, "message": message}, ensure_ascii=False), encoding="utf-8")
            return None
        if status == "020":
            raise DartQuotaExceeded(status, message)
        raise DartError(status, message)

    # -- 고유번호 -----------------------------------------------------------------
    def corp_codes(self, use_cache: bool = True) -> list[dict]:
        """corpCode.xml: corp_code, corp_name, stock_code, modify_date.
        상장 여부·시장 정보는 들어 있지 않다."""
        zpath = self.get_zip("corpCode", {}, use_cache=use_cache)
        if zpath is None:
            raise RuntimeError("corpCode.xml 을 받지 못했습니다.")
        with zipfile.ZipFile(zpath) as zf:
            xml_bytes = zf.read(zf.namelist()[0])
        rows = []
        for _, el in etree.iterparse(io.BytesIO(xml_bytes), tag="list"):
            rows.append(
                {
                    "corp_code": (el.findtext("corp_code") or "").strip(),
                    "corp_name": (el.findtext("corp_name") or "").strip(),
                    "stock_code": (el.findtext("stock_code") or "").strip(),
                    "modify_date": (el.findtext("modify_date") or "").strip(),
                }
            )
            el.clear()
        return rows

    def close(self) -> None:
        self._http.close()
