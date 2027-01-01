"""Read-only daily health check for GLORIA official deployments (zero CDP)."""
import argparse
import concurrent.futures
from datetime import datetime, timezone
import gzip
import importlib.util
import json
import os
from pathlib import Path
import posixpath
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_REPO = "seasnakes/gloria-prompt-archive"
BILIBILI_ENTRY_URL = "https://www.bilibili.com/toy/gloria/index.html"
PAGES_ENTRY_URL = "https://seasnakes.github.io/gloria-prompt-archive/"
PAGES_CATALOG_URL = "https://seasnakes.github.io/gloria-prompt-archive/data/catalog.json"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ALERT_ISSUE_TITLE = "[GLORIA 巡检异常] 线上正式版健康检查告警"
ALERT_ISSUE_LABEL = "health-check"


def load_publish_toy():
    path = Path(__file__).resolve().with_name("publish-toy.py")
    spec = importlib.util.spec_from_file_location("publish_toy", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fmt_bj(dt):
    if not dt:
        return "未知"
    return dt.astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S")


def parse_iso_dt(value):
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(TZ)


def parse_unix_ts(ts):
    if ts is None:
        return None
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(TZ)


def extract_iframe_url_from_html(html):
    match = re.search(
        r"https://www\.bilibilitoy\.com/toy/gloria/[^\"'\s<>]+/index\.html",
        html or "",
    )
    return match.group(0) if match else None


def extract_version_id_from_path(version_path):
    match = re.search(r"-v(\d+)/", version_path or "")
    return int(match.group(1)) if match else None


def github_api_request(url, token="", method="GET", payload=None):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "gloria-health-check",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    with urlopen(req, timeout=20) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode("utf-8")) if raw else {}


def evaluate_workflow_runs(workflow_file, runs, now, max_sync_age_hours=24.0):
    latest_run = runs[0] if runs else None
    latest_success = None
    unrecovered_failures = []
    skipped_since_success = []

    for run in runs:
        status = run.get("status")
        conclusion = run.get("conclusion")
        if status == "completed" and conclusion == "success":
            latest_success = run
            break
        if status == "completed":
            if conclusion == "skipped":
                skipped_since_success.append(run)
            else:
                unrecovered_failures.append(run)

    latest_success_dt = parse_iso_dt(latest_success.get("updated_at")) if latest_success else None
    age_hours = (
        round((now - latest_success_dt).total_seconds() / 3600.0, 2)
        if latest_success_dt
        else None
    )

    issues = []
    if not latest_success:
        issues.append(f"{workflow_file} 最近 {len(runs)} 次运行均无成功记录")
    elif age_hours is not None and age_hours > max_sync_age_hours:
        issues.append(
            f"{workflow_file} 最近一次成功已超过 {max_sync_age_hours:.0f} 小时"
            f"（距今 {age_hours:.2f} 小时，最后成功 {fmt_bj(latest_success_dt)}）"
        )

    if unrecovered_failures:
        newest_fail = unrecovered_failures[0]
        issues.append(
            f"{workflow_file} 存在未恢复失败 #{newest_fail.get('run_number')}"
            f"（{newest_fail.get('conclusion')}）"
        )
    elif skipped_since_success and workflow_file == "toy-publish.yml":
        newest_skip = skipped_since_success[0]
        issues.append(
            f"{workflow_file} 最近一次触发 #{newest_skip.get('run_number')} 被跳过（可能上游 pages.yml 失败）"
        )

    return {
        "workflow": workflow_file,
        "ok": len(issues) == 0,
        "latestRun": {
            "id": latest_run.get("id"),
            "runNumber": latest_run.get("run_number"),
            "event": latest_run.get("event"),
            "status": latest_run.get("status"),
            "conclusion": latest_run.get("conclusion"),
            "createdAt": fmt_bj(parse_iso_dt(latest_run.get("created_at"))),
            "updatedAt": fmt_bj(parse_iso_dt(latest_run.get("updated_at"))),
            "htmlUrl": latest_run.get("html_url"),
        }
        if latest_run
        else None,
        "latestSuccess": {
            "id": latest_success.get("id"),
            "runNumber": latest_success.get("run_number"),
            "event": latest_success.get("event"),
            "createdAt": fmt_bj(parse_iso_dt(latest_success.get("created_at"))),
            "updatedAt": fmt_bj(latest_success_dt),
            "ageHours": age_hours,
            "htmlUrl": latest_success.get("html_url"),
        }
        if latest_success
        else None,
        "unrecoveredFailure": {
            "id": unrecovered_failures[0].get("id"),
            "runNumber": unrecovered_failures[0].get("run_number"),
            "conclusion": unrecovered_failures[0].get("conclusion"),
            "updatedAt": fmt_bj(parse_iso_dt(unrecovered_failures[0].get("updated_at"))),
            "htmlUrl": unrecovered_failures[0].get("html_url"),
            "firstFailedStep": None,
        }
        if unrecovered_failures
        else None,
        "issues": issues,
    }


def fetch_first_failed_step(repo, run_id, token=""):
    url = f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/jobs?per_page=30"
    try:
        data = github_api_request(url, token=token)
    except (HTTPError, URLError, TimeoutError, ValueError):
        return None
    for job in data.get("jobs", []):
        if job.get("conclusion") in ("failure", "timed_out", "cancelled"):
            for step in job.get("steps", []):
                if step.get("conclusion") in ("failure", "timed_out", "cancelled"):
                    return f"{job.get('name')} / {step.get('name')}"
            return job.get("name")
    return None


def check_workflows(repo, token, now, max_sync_age_hours=24.0):
    results = {}
    for wf in ("pages.yml", "toy-publish.yml"):
        url = f"https://api.github.com/repos/{repo}/actions/workflows/{wf}/runs?per_page=5"
        try:
            data = github_api_request(url, token=token)
            res = evaluate_workflow_runs(
                wf, data.get("workflow_runs", []), now, max_sync_age_hours=max_sync_age_hours
            )
            if res["unrecoveredFailure"]:
                step = fetch_first_failed_step(repo, res["unrecoveredFailure"]["id"], token=token)
                res["unrecoveredFailure"]["firstFailedStep"] = step
                if step:
                    res["issues"].append(f"{wf} 最初失败步骤：{step}")
            results[wf] = res
        except (HTTPError, URLError, TimeoutError, ValueError) as exc:
            results[wf] = {
                "workflow": wf,
                "ok": False,
                "latestRun": None,
                "latestSuccess": None,
                "unrecoveredFailure": None,
                "issues": [f"查询 {wf} 运行记录失败：{type(exc).__name__}"],
            }
    return results


def check_toy_status(binary="toy"):
    publish_toy = load_publish_toy()
    token = os.environ.get("TOY_SESSION_TOKEN", "")
    try:
        with publish_toy.session() as active_token:
            user = publish_toy.cli([binary, "whoami", "--json"], active_token)
            if user.get("uid") != publish_toy.OWNER_UID:
                raise ValueError("Toy session belongs to a different creator")
            listing = publish_toy.cli([binary, "mylist", "--json"], active_token)
            target = next(
                (i for i in listing.get("list", []) if str(i.get("id")) == publish_toy.TOY_ID),
                None,
            )
            if not target or target.get("url") != publish_toy.TOY_URL:
                raise ValueError("Target Gloria Toy not found in mylist")
    except Exception as exc:
        msg = publish_toy.safe_message(str(exc), token)
        return {
            "ok": False,
            "toyId": publish_toy.TOY_ID,
            "status": None,
            "visibility": None,
            "disposalStatus": None,
            "versionId": None,
            "submitTime": None,
            "publishedAt": None,
            "issues": [f"toy mylist 查询失败：{msg}"],
        }

    status = target.get("status")
    disposal = target.get("disposal_status")
    issues = []
    if status == "auditing":
        issues.append("Toy 当前处于审核中（auditing），新版本尚未正式上线")
    elif status != "published":
        issues.append(f"Toy 状态异常：{status}")
    if disposal and disposal != "NONE":
        issues.append(f"Toy 存在平台处置状态：{disposal}")

    return {
        "ok": len(issues) == 0,
        "toyId": str(target.get("id")),
        "title": target.get("title"),
        "status": status,
        "visibility": target.get("visibility"),
        "disposalStatus": disposal,
        "versionId": target.get("version_id"),
        "submitTime": fmt_bj(parse_unix_ts(target.get("submit_time"))),
        "publishedAt": fmt_bj(parse_unix_ts(target.get("mtime"))),
        "issues": issues,
    }


def fetch_json_url(url, referer=None, timeout=25):
    headers = {"Cache-Control": "no-cache", "User-Agent": USER_AGENT, "Accept-Encoding": "gzip"}
    if referer:
        headers["Referer"] = referer
    with urlopen(Request(url, headers=headers), timeout=timeout) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return resp.status, json.loads(raw.decode("utf-8"))


def verify_cover_url(url, referer):
    req = Request(url, headers={"Referer": referer, "User-Agent": USER_AGENT})
    try:
        with urlopen(req, timeout=15) as resp:
            media_type = resp.headers.get_content_type()
            has_body = bool(resp.read(16))
            ok = resp.status == 200 and media_type.startswith("image/") and has_body
            return {"status": resp.status, "contentType": media_type, "ok": ok}
    except HTTPError as err:
        with err:
            return {
                "status": err.code,
                "contentType": err.headers.get_content_type() if err.headers else "unknown",
                "ok": False,
            }
    except (URLError, TimeoutError) as err:
        return {"status": None, "contentType": type(err).__name__, "ok": False}


def evaluate_catalog_media(
    catalog,
    referer,
    now,
    min_remaining_hours=10.0,
    max_sync_age_hours=24.0,
    cover_verifier=verify_cover_url,
):
    count = int(catalog.get("count") or 0)
    updated_dt = parse_iso_dt(catalog.get("updatedAt"))
    expires_dt = parse_iso_dt(catalog.get("mediaExpiresAt"))
    remaining_hours = (
        round((expires_dt - now).total_seconds() / 3600.0, 2) if expires_dt else None
    )
    sync_age_hours = (
        round((now - updated_dt).total_seconds() / 3600.0, 2) if updated_dt else None
    )

    covers = [
        item["cover"]
        for item in catalog.get("items", [])
        if urlsplit(item.get("cover") or "").scheme == "https"
    ]

    issues = []
    if count <= 0:
        issues.append("catalog 作品数量为 0")
    if not updated_dt or not expires_dt:
        issues.append("catalog 缺少 updatedAt 或 mediaExpiresAt 字段")
    else:
        if sync_age_hours is not None and sync_age_hours > max_sync_age_hours:
            issues.append(
                f"最近同步已超过 {max_sync_age_hours:.0f} 小时（距今 {sync_age_hours:.2f} 小时）"
            )
        if remaining_hours is not None and remaining_hours <= 0:
            issues.append(f"媒体链接已过期（剩余 {remaining_hours:.2f} 小时）")
        elif remaining_hours is not None and remaining_hours < min_remaining_hours:
            issues.append(
                f"媒体链接剩余有效期不足 {min_remaining_hours:.0f} 小时（剩余 {remaining_hours:.2f} 小时）"
            )

    cover_results = []
    if len(covers) < 6:
        issues.append(f"可用 HTTPS 封面数量不足 6 张（仅 {len(covers)} 张）")
    else:
        indices = [round(i * (len(covers) - 1) / 5) for i in range(6)]
        selected = [covers[i] for i in indices]
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            cover_results = list(pool.map(lambda u: cover_verifier(u, referer), selected))
        failed_covers = [r for r in cover_results if not r["ok"]]
        if failed_covers:
            issues.append(f"封面抽检失败 {len(failed_covers)}/{len(cover_results)} 张")

    return {
        "ok": len(issues) == 0,
        "count": count,
        "updatedAt": fmt_bj(updated_dt),
        "mediaExpiresAt": fmt_bj(expires_dt),
        "remainingHours": remaining_hours,
        "syncAgeHours": sync_age_hours,
        "coversPassed": sum(1 for r in cover_results if r["ok"]),
        "coversTotal": len(cover_results),
        "covers": cover_results,
        "issues": issues,
    }


def check_catalog_endpoint(
    catalog_url,
    referer,
    now,
    min_remaining_hours=10.0,
    max_sync_age_hours=24.0,
    catalog_data=None,
):
    try:
        if catalog_data is None:
            status, catalog_data = fetch_json_url(catalog_url, referer=referer)
        else:
            status = 200
    except (HTTPError, URLError, TimeoutError, ValueError) as exc:
        return {
            "ok": False,
            "httpStatus": getattr(exc, "code", None),
            "count": None,
            "updatedAt": None,
            "mediaExpiresAt": None,
            "remainingHours": None,
            "syncAgeHours": None,
            "coversPassed": 0,
            "coversTotal": 0,
            "covers": [],
            "issues": [f"拉取目录失败：{type(exc).__name__}"],
        }
    res = evaluate_catalog_media(
        catalog_data,
        referer=referer,
        now=now,
        min_remaining_hours=min_remaining_hours,
        max_sync_age_hours=max_sync_age_hours,
    )
    res["httpStatus"] = status
    return res


def check_bilibili_browser(browser_channel=""):
    """Launch standalone headless Chromium via Playwright (no Chrome CDP)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {
            "ok": False,
            "verified": False,
            "versionPath": None,
            "iframeVersionId": None,
            "cards": 0,
            "galleryCount": None,
            "details": [],
            "catalog": None,
            "issues": ["未安装 playwright，无法执行无头浏览器检查"],
        }

    launch_kwargs = {"headless": True}
    if browser_channel:
        launch_kwargs["channel"] = browser_channel

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_kwargs)
            try:
                context = browser.new_context(
                    user_agent=USER_AGENT,
                    viewport={"width": 1280, "height": 900},
                )
                page = context.new_page()
                page.goto(BILIBILI_ENTRY_URL, wait_until="domcontentloaded", timeout=35000)

                iframe_src = None
                login_gate = False
                deadline = time.monotonic() + 18.0
                while time.monotonic() < deadline:
                    state = page.evaluate(
                        """() => {
                            const iframe = [...document.querySelectorAll('iframe')].find(el =>
                                (el.src || '').startsWith('https://www.bilibilitoy.com/toy/gloria/')
                            );
                            return {
                                gate: !!window.__TOY_LOGIN_GATE__,
                                src: iframe ? iframe.src : null
                            };
                        }"""
                    )
                    if state.get("gate"):
                        login_gate = True
                        break
                    if state.get("src"):
                        iframe_src = state["src"]
                        break
                    time.sleep(0.5)

                if login_gate:
                    return {
                        "ok": False,
                        "verified": False,
                        "versionPath": None,
                        "iframeVersionId": None,
                        "cards": 0,
                        "galleryCount": None,
                        "details": [],
                        "catalog": None,
                        "issues": ["B 站正式入口触发登录门禁（__TOY_LOGIN_GATE__）"],
                    }
                if not iframe_src:
                    return {
                        "ok": False,
                        "verified": False,
                        "versionPath": None,
                        "iframeVersionId": None,
                        "cards": 0,
                        "galleryCount": None,
                        "details": [],
                        "catalog": None,
                        "issues": ["B 站正式入口未找到指向 bilibilitoy.com 的 iframe"],
                    }

                iframe_el = page.query_selector(
                    "iframe[src^='https://www.bilibilitoy.com/toy/gloria/']"
                )
                frame = iframe_el.content_frame() if iframe_el else None
                if not frame:
                    return {
                        "ok": False,
                        "verified": False,
                        "versionPath": urlsplit(iframe_src).path,
                        "iframeVersionId": extract_version_id_from_path(urlsplit(iframe_src).path),
                        "cards": 0,
                        "galleryCount": None,
                        "details": [],
                        "catalog": None,
                        "issues": ["无法附着到正式入口 iframe 上下文"],
                    }

                frame.wait_for_selector("#gallery .work-card", timeout=25000)
                summary = frame.evaluate(
                    """() => {
                        const gallery = document.querySelector('#gallery');
                        const imgs = [...gallery.querySelectorAll('.card-media img')];
                        const active = imgs.filter(img => img.currentSrc || img.src);
                        return {
                            cards: gallery.querySelectorAll('.work-card').length,
                            versionPath: location.pathname,
                            galleryCount: document.querySelector('#total-count')?.textContent || null,
                            loaded: active.filter(img => img.complete && img.naturalWidth > 0).length,
                            failed: active.filter(img => img.complete && img.naturalWidth === 0).length
                        };
                    }"""
                )

                version_path = summary.get("versionPath") or urlsplit(iframe_src).path
                version_dir = posixpath.dirname(version_path)
                catalog_url = f"https://www.bilibilitoy.com{version_dir}/data/catalog.json"
                referer = f"https://www.bilibilitoy.com{version_path}"
                _, catalog = fetch_json_url(catalog_url, referer=referer)

                sample_ids = [
                    item["id"]
                    for item in catalog.get("items", [])
                    if not item.get("video")
                    and urlsplit(item.get("cover") or "").scheme == "https"
                ][:3]

                outcomes = []
                for item_id in sample_ids:
                    prev_src = frame.evaluate(
                        """() => {
                            const img = document.querySelector('#work-image');
                            return img ? (img.currentSrc || img.src || '') : '';
                        }"""
                    )
                    frame.evaluate(
                        f"""() => {{
                            location.hash = {json.dumps('#work/' + str(item_id))};
                            window.dispatchEvent(new PopStateEvent('popstate'));
                        }}"""
                    )
                    outcome = {"id": item_id, "status": "timeout", "width": 0}
                    img_deadline = time.monotonic() + 12.0
                    while time.monotonic() < img_deadline:
                        time.sleep(0.35)
                        st = frame.evaluate(
                            """(prevSrc) => {
                                const img = document.querySelector('#work-image');
                                if (!img) return {state: 'missing', width: 0};
                                const cur = img.currentSrc || img.src || '';
                                if (!cur || (prevSrc && cur === prevSrc)) {
                                    return {state: 'pending', width: 0};
                                }
                                if (!img.complete) return {state: 'loading', width: 0};
                                return {
                                    state: img.naturalWidth > 0 ? 'loaded' : 'failed',
                                    width: img.naturalWidth
                                };
                            }""",
                            prev_src,
                        )
                        if st.get("state") in ("loaded", "failed"):
                            outcome = {
                                "id": item_id,
                                "status": st["state"],
                                "width": st.get("width", 0),
                            }
                            break
                    outcomes.append(outcome)

                issues = []
                if summary.get("cards", 0) <= 0:
                    issues.append("正式页画廊卡片数量为 0")
                if summary.get("failed", 0) > 0:
                    issues.append(f"正式页画廊存在 {summary['failed']} 张已加载失败的图片")
                if len(outcomes) < 3 or not all(r["status"] == "loaded" for r in outcomes):
                    failed_ids = [r["id"] for r in outcomes if r["status"] != "loaded"]
                    issues.append(f"详情图浏览器解码失败或超时：{failed_ids or '样本不足 3 件'}")

                return {
                    "ok": len(issues) == 0,
                    "verified": True,
                    "versionPath": version_path,
                    "iframeVersionId": extract_version_id_from_path(version_path),
                    "cards": summary.get("cards", 0),
                    "galleryCount": summary.get("galleryCount"),
                    "galleryFailed": summary.get("failed", 0),
                    "details": outcomes,
                    "catalog": catalog,
                    "catalogUrl": catalog_url,
                    "referer": referer,
                    "issues": issues,
                }
            finally:
                browser.close()
    except Exception as exc:
        return {
            "ok": False,
            "verified": False,
            "versionPath": None,
            "iframeVersionId": None,
            "cards": 0,
            "galleryCount": None,
            "details": [],
            "catalog": None,
            "issues": [f"无头浏览器检查异常：{type(exc).__name__}"],
        }


def build_markdown_report(result, repo, run_url=""):
    ok = result["ok"]
    checked_at = result["checkedAt"]
    toy = result.get("toy") or {}
    bili_browser = result.get("bilibiliBrowser") or {}
    bili_media = result.get("bilibiliMedia") or {}
    pages_media = result.get("pagesMedia") or {}
    workflows = result.get("workflows") or {}

    if ok:
        v_id = toy.get("versionId") or bili_browser.get("iframeVersionId") or "未知"
        pages_note = ""
        if pages_media:
            pages_note = (
                f"；GitHub Pages 同步正常（作品 `{pages_media.get('count')}`，"
                f"封面 `{pages_media.get('coversPassed')}/{pages_media.get('coversTotal')}`，"
                f"剩余 `{pages_media.get('remainingHours')}` 小时）"
            )
        return (
            f"### GLORIA 线上巡检正常\n\n"
            f"北京时间 `{checked_at}` 巡检全部通过：正式版 `v{v_id}`（上线时间 `{toy.get('publishedAt', '未知')}`），"
            f"作品数 `{bili_media.get('count')}`，详情图 `3/3` 解码成功、封面 `{bili_media.get('coversPassed')}/{bili_media.get('coversTotal')}` 抽检 `200 image/*`，"
            f"媒体到期时间 `{bili_media.get('mediaExpiresAt')}`（剩余 `{bili_media.get('remainingHours')}` 小时）{pages_note}。\n"
        )

    lines = [
        "### GLORIA 线上每日健康巡检异常报告",
        "",
        f"- **检查时间（北京时间）**：`{checked_at}`（`Asia/Shanghai`）",
        f"- **异常摘要（共 {len(result['issues'])} 项）**：",
    ]
    for issue in result["issues"]:
        lines.append(f"  - {issue}")

    lines.extend(
        [
            f"- **最后确认的正式版发布时间（北京时间）**：`{toy.get('publishedAt') or '未获取'}`"
            + (
                f"（`status={toy.get('status')}`, `version_id={toy.get('versionId')}`, 提交 `{toy.get('submitTime')}`）"
                if toy.get("status")
                else ""
            ),
            "- **各入口核验结果**：",
        ]
    )

    if bili_browser.get("verified") and bili_media:
        decoded = sum(1 for d in bili_browser.get("details", []) if d.get("status") == "loaded")
        lines.append(
            f"  - **B 站正式入口**：{'正常' if (bili_browser.get('ok') and bili_media.get('ok')) else '异常'}"
            f"（`versionPath={bili_browser.get('versionPath')}`，作品 `{bili_media.get('count')}`，"
            f"详情图解码 `{decoded}/{len(bili_browser.get('details', []))}`，"
            f"封面 GET `{bili_media.get('coversPassed')}/{bili_media.get('coversTotal')}`，"
            f"媒体到期 `{bili_media.get('mediaExpiresAt')}`，剩余 `{bili_media.get('remainingHours')}` 小时）"
        )
    else:
        lines.append("  - **B 站正式入口**：**未直接核验 / 检查失败**")

    if pages_media:
        lines.append(
            f"  - **GitHub Pages 公开目录**（独立核验，不替代 B 站正式页）："
            f"{'正常' if pages_media.get('ok') else '异常'}"
            f"（作品 `{pages_media.get('count')}`，"
            f"封面 GET `{pages_media.get('coversPassed')}/{pages_media.get('coversTotal')}`，"
            f"媒体到期 `{pages_media.get('mediaExpiresAt')}`，剩余 `{pages_media.get('remainingHours')}` 小时）"
        )

    lines.append("- **相关链接**：")
    lines.append(f"  - B 站正式入口：{BILIBILI_ENTRY_URL}")
    lines.append(f"  - GitHub Pages 公开入口：{PAGES_ENTRY_URL}")
    for wf in ("pages.yml", "toy-publish.yml"):
        wf_res = workflows.get(wf) or {}
        if wf_res.get("unrecoveredFailure"):
            f_info = wf_res["unrecoveredFailure"]
            step_txt = f"（最初失败步骤：{f_info['firstFailedStep']}）" if f_info.get("firstFailedStep") else ""
            lines.append(
                f"  - `{wf}` 未恢复失败 `#{f_info['runNumber']}`{step_txt}：{f_info['htmlUrl']}"
            )
        if wf_res.get("latestSuccess"):
            s_info = wf_res["latestSuccess"]
            lines.append(
                f"  - `{wf}` 最近成功 `#{s_info['runNumber']}`（{s_info['updatedAt']}）：{s_info['htmlUrl']}"
            )
    if run_url:
        lines.append(f"  - 本次巡检运行：{run_url}")

    return "\n".join(lines) + "\n"


def sync_alert_issue(repo, token, result, markdown_body, run_url=""):
    if not token:
        return
    base_url = f"https://api.github.com/repos/{repo}/issues"
    try:
        open_issues = github_api_request(f"{base_url}?state=open&per_page=30", token=token)
    except (HTTPError, URLError, TimeoutError, ValueError):
        return

    existing = next(
        (
            issue
            for issue in open_issues
            if not issue.get("pull_request") and issue.get("title") == ALERT_ISSUE_TITLE
        ),
        None,
    )

    if result["ok"]:
        if existing:
            number = existing["number"]
            note = (
                f"北京时间 `{result['checkedAt']}` 巡检已全部恢复正常，自动关闭本告警。\n\n"
                + (f"本次巡检运行：{run_url}\n" if run_url else "")
            )
            try:
                github_api_request(
                    f"{base_url}/{number}/comments", token=token, method="POST", payload={"body": note}
                )
                github_api_request(
                    f"{base_url}/{number}", token=token, method="PATCH", payload={"state": "closed"}
                )
            except (HTTPError, URLError, TimeoutError, ValueError):
                pass
        return

    # Ensure label exists (best-effort)
    try:
        github_api_request(
            f"https://api.github.com/repos/{repo}/labels",
            token=token,
            method="POST",
            payload={
                "name": ALERT_ISSUE_LABEL,
                "color": "d93f0b",
                "description": "Automated GLORIA health check alerts",
            },
        )
    except (HTTPError, URLError, TimeoutError, ValueError):
        pass

    if existing:
        number = existing["number"]
        try:
            github_api_request(
                f"{base_url}/{number}",
                token=token,
                method="PATCH",
                payload={"body": markdown_body},
            )
            github_api_request(
                f"{base_url}/{number}/comments",
                token=token,
                method="POST",
                payload={"body": markdown_body},
            )
        except (HTTPError, URLError, TimeoutError, ValueError):
            pass
    else:
        try:
            github_api_request(
                base_url,
                token=token,
                method="POST",
                payload={
                    "title": ALERT_ISSUE_TITLE,
                    "body": markdown_body,
                    "labels": [ALERT_ISSUE_LABEL],
                },
            )
        except (HTTPError, URLError, TimeoutError, ValueError):
            pass


def run_health_check(args):
    now = datetime.now(TZ)
    gh_token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    all_issues = []

    workflows = {}
    if not args.skip_workflows:
        workflows = check_workflows(
            args.repository, gh_token, now, max_sync_age_hours=args.max_sync_age_hours
        )
        for wf_res in workflows.values():
            all_issues.extend(wf_res["issues"])

    toy = None
    if not args.skip_toy:
        toy = check_toy_status(binary=args.toy_binary)
        all_issues.extend(toy["issues"])

    bili_browser = None
    bili_media = None
    pages_media = None

    if not args.skip_browser:
        bili_browser = check_bilibili_browser(browser_channel=args.browser_channel)
        all_issues.extend(bili_browser["issues"])
        if bili_browser.get("verified") and bili_browser.get("catalog") is not None:
            bili_media = check_catalog_endpoint(
                bili_browser["catalogUrl"],
                bili_browser["referer"],
                now,
                min_remaining_hours=args.min_remaining_hours,
                max_sync_age_hours=args.max_sync_age_hours,
                catalog_data=bili_browser["catalog"],
            )
            all_issues.extend(bili_media["issues"])
        else:
            # Bilibili browser check failed: check GitHub Pages separately for diagnosis
            pages_media = check_catalog_endpoint(
                PAGES_CATALOG_URL,
                PAGES_ENTRY_URL,
                now,
                min_remaining_hours=args.min_remaining_hours,
                max_sync_age_hours=args.max_sync_age_hours,
            )

    if args.always_check_pages and pages_media is None:
        pages_media = check_catalog_endpoint(
            PAGES_CATALOG_URL,
            PAGES_ENTRY_URL,
            now,
            min_remaining_hours=args.min_remaining_hours,
            max_sync_age_hours=args.max_sync_age_hours,
        )
        if not pages_media["ok"]:
            all_issues.extend([f"GitHub Pages：{m}" for m in pages_media["issues"]])

    # Strip full catalog dict before serializing report (never dump temporary URLs)
    if bili_browser and "catalog" in bili_browser:
        bili_browser = {k: v for k, v in bili_browser.items() if k not in ("catalog", "catalogUrl", "referer")}

    result = {
        "ok": len(all_issues) == 0,
        "checkedAt": fmt_bj(now),
        "workflows": workflows,
        "toy": toy,
        "bilibiliBrowser": bili_browser,
        "bilibiliMedia": bili_media,
        "pagesMedia": pages_media,
        "issues": all_issues,
    }

    run_url = ""
    if os.environ.get("GITHUB_SERVER_URL") and os.environ.get("GITHUB_REPOSITORY") and os.environ.get("GITHUB_RUN_ID"):
        run_url = (
            f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
            f"/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        )

    markdown = build_markdown_report(result, args.repository, run_url=run_url)
    print(markdown)

    if args.report_file:
        Path(args.report_file).write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    if args.summary_file:
        with open(args.summary_file, "a", encoding="utf-8") as stream:
            stream.write(markdown)
    elif os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write(markdown)

    if args.sync_issue:
        sync_alert_issue(args.repository, gh_token, result, markdown, run_url=run_url)

    return 0 if result["ok"] else 1


def main():
    parser = argparse.ArgumentParser(description="GLORIA read-only daily health check")
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY") or DEFAULT_REPO)
    parser.add_argument("--toy-binary", default="toy")
    parser.add_argument("--browser-channel", default="")
    parser.add_argument("--min-remaining-hours", type=float, default=10.0)
    parser.add_argument("--max-sync-age-hours", type=float, default=24.0)
    parser.add_argument("--skip-workflows", action="store_true")
    parser.add_argument("--skip-toy", action="store_true")
    parser.add_argument("--skip-browser", action="store_true")
    parser.add_argument("--always-check-pages", action="store_true")
    parser.add_argument("--report-file", default="")
    parser.add_argument("--summary-file", default="")
    parser.add_argument("--sync-issue", action="store_true")
    args = parser.parse_args()
    raise SystemExit(run_health_check(args))


if __name__ == "__main__":
    main()
