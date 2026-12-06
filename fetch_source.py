#!/usr/bin/env python3
"""抓取自有直播源，生成标准 M3U 播放列表与统计文件。

默认读取环境变量 SOURCE_URL（未设置时使用 https://wujb.cc.cd/），
输出到 output/ 目录：source_raw.txt、live.m3u、stats.json。
"""

from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib import error, request

DEFAULT_URL = "https://wujb.cc.cd/"
GENRE_MARK = "#genre#"

USER_AGENTS = [
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
        "Mobile/15E148 Safari/604.1"
    ),
]


def decode_content(raw: bytes, charset: str | None) -> str:
    candidates = [charset, "utf-8-sig", "utf-8", "gb18030"]
    for enc in candidates:
        if not enc:
            continue
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def build_request(url: str, user_agent: str, extra_headers: dict) -> request.Request:
    headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": url.rsplit("/", 1)[0] + "/",
        "Connection": "close",
    }
    headers.update(extra_headers)
    return request.Request(url, headers=headers)


def fetch(url: str, timeout: float, retries: int, extra_headers: dict) -> tuple[str, str]:
    failures: list[str] = []
    for user_agent in USER_AGENTS:
        for attempt in range(1, retries + 1):
            try:
                req = build_request(url, user_agent, extra_headers)
                ctx = ssl.create_default_context()
                with request.urlopen(req, timeout=timeout, context=ctx) as resp:
                    raw = resp.read()
                    charset = resp.headers.get_content_charset()
                return decode_content(raw, charset), user_agent
            except error.HTTPError as exc:
                body = exc.read(300).decode("utf-8", "replace").strip()
                failures.append(f"HTTP {exc.code} (UA {user_agent[:24]}...): {body[:120]}")
                if exc.code in (401, 403, 404):
                    break
            except Exception as exc:  # noqa: BLE001 - 网络异常需统一记录
                failures.append(f"{type(exc).__name__}: {exc}")
            if attempt < retries:
                time.sleep(min(2 * attempt, 6))
    raise RuntimeError("抓取失败，尝试记录:\n  - " + "\n  - ".join(failures))


def parse_source(text: str) -> tuple[list[dict], dict]:
    groups: list[dict] = []
    seen_keys: set[tuple[str, str, str]] = set()
    seen_urls: set[str] = set()
    current: dict | None = None
    invalid_lines = 0
    raw_channels = 0

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if line.endswith(GENRE_MARK):
            group_name = line[: -len(GENRE_MARK)].strip().rstrip(",").strip()
            current = {"name": group_name or "未命名分组", "channels": []}
            groups.append(current)
            continue

        if current is None:
            current = {"name": "未分组", "channels": []}
            groups.append(current)

        if "," not in line:
            invalid_lines += 1
            continue

        name, channel_url = (part.strip() for part in line.split(",", 1))
        if not channel_url.lower().startswith(("http://", "https://")):
            invalid_lines += 1
            continue

        raw_channels += 1
        seen_urls.add(channel_url)
        key = (current["name"], name, channel_url)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        current["channels"].append({"name": name, "url": channel_url})

    channel_count = sum(len(group["channels"]) for group in groups)
    stats = {
        "group_count": len(groups),
        "channel_count": channel_count,
        "duplicate_url_count": raw_channels - len(seen_urls),
        "invalid_line_count": invalid_lines,
        "groups": [
            {"name": group["name"], "count": len(group["channels"])} for group in groups
        ],
    }
    return groups, stats


def write_m3u(groups: list[dict], path: Path) -> None:
    lines = ["#EXTM3U"]
    for group in groups:
        group_title = group["name"].replace('"', "'")
        for channel in group["channels"]:
            name = channel["name"].replace("\n", " ").replace('"', "'")
            lines.append(f'#EXTINF:-1 group-title="{group_title}",{name}')
            lines.append(channel["url"])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_extra_headers() -> dict:
    raw = os.getenv("EXTRA_HEADERS", "").strip()
    if not raw:
        return {}
    headers = json.loads(raw)
    if not isinstance(headers, dict):
        raise ValueError("EXTRA_HEADERS 必须是 JSON 对象")
    return headers


def main() -> int:
    parser = argparse.ArgumentParser(description="抓取直播源并生成 M3U")
    parser.add_argument("--url", default=os.getenv("SOURCE_URL", DEFAULT_URL))
    parser.add_argument("--output-dir", default=os.getenv("OUTPUT_DIR", "output"))
    parser.add_argument("--timeout", type=float, default=float(os.getenv("TIMEOUT", "30")))
    parser.add_argument("--retries", type=int, default=int(os.getenv("RETRIES", "3")))
    parser.add_argument("--dry-run", action="store_true", help="只打印统计，不写文件")
    args = parser.parse_args()

    try:
        extra_headers = load_extra_headers()
        text, used_ua = fetch(args.url, args.timeout, args.retries, extra_headers)
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    groups, stats = parse_source(text)
    if stats["channel_count"] == 0:
        print("[ERROR] 解析到 0 个频道，已中止写入，避免覆盖历史结果", file=sys.stderr)
        return 1

    stats.update(
        {
            "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source_url": args.url,
            "user_agent": used_ua,
        }
    )

    if args.dry_run:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "source_raw.txt").write_text(text, encoding="utf-8")
    write_m3u(groups, output_dir / "live.m3u")
    (output_dir / "stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    print(
        f"[OK] {stats['fetched_at']} 抓取成功："
        f"{stats['group_count']} 个分组 / {stats['channel_count']} 个频道 / "
        f"重复 URL {stats['duplicate_url_count']} 条 / 异常行 {stats['invalid_line_count']} 行"
    )
    print(f"[OK] 已写入 {output_dir / 'source_raw.txt'}、{output_dir / 'live.m3u'}、{output_dir / 'stats.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
