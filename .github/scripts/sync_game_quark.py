#!/usr/bin/env python3
"""
自动检查植物大战僵尸杂交版官方最新版本（PC + 安卓），
通过作者夸克账号服务端秒转存至作者网盘并生成永久公开分享链接，
最后更新仓库根目录 quark_update.json 的 game 字段（保留 mod 字段不变）。
"""

import datetime
import json
import os
import re
import sys
import time
from collections import deque
from http.cookiejar import Cookie, CookieJar
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener

OFFICIAL_VERSION_API = "https://api.pvzhe.com/new_version"
OFFICIAL_DOWNLOADS_PAGE = "https://www.pvzhe.com/downloads"
QUARK_API = "https://drive-pc.quark.cn/1/clouddrive/"
QUARK_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) quark-cloud-drive/3.14.2 Chrome/112.0.5615.165 "
    "Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch"
)
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
SHARE_RE = re.compile(r"https?://pan\.quark\.cn/s/([0-9A-Za-z]{8,32})\b")
PASSCODE_RE = re.compile(r"(?:[?&]pwd=|提取码[:：]?\s*)([0-9A-Za-z]{4})")
CATALOG_PATH = Path("quark_update.json")
MAX_ARCHIVE_SIZE = 2**31 - 1

WIN_EXCLUDES = (
    "apk", "安卓", "android", "手机", "ios", "鸿蒙", "harmony", "mac", "linux",
    "启动器", "launcher", "编辑器", "editor", "存档", "修改器", "关卡", "builder", "补丁说明",
)
APK_EXCLUDES = (
    "ios", "鸿蒙", "harmony", "mac", "linux", "winlator", "模拟器", "magpie",
    "启动器", "launcher", "编辑器", "editor", "存档", "修改器", "关卡", "builder", "补丁说明",
)


class HTTPSOnlyRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlparse(newurl).scheme != "https":
            raise RuntimeError(f"Blocked non-HTTPS redirect: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def normalize_version(raw):
    if isinstance(raw, list):
        parts = [int(x) for x in raw]
    else:
        s = str(raw or "").strip().lstrip("vV")
        if not s:
            return ""
        parts = [int(x) for x in s.split(".") if x.isdigit()]
    if len(parts) < 2:
        return ""
    while len(parts) > 3 and parts[-1] == 0:
        parts.pop()
    while len(parts) < 3:
        parts.append(0)
    return ".".join(str(x) for x in parts)


def version_tuple(v):
    nums = [int(x) for x in normalize_version(v).split(".") if x.isdigit()]
    return tuple((nums + [0, 0, 0, 0])[:4])


def build_version_regex(version):
    parts = [p for p in normalize_version(version).split(".") if p]
    while len(parts) > 2 and parts[-1] == "0":
        parts.pop()
    core = r"\.".join(re.escape(p) for p in parts)
    return re.compile(r"(?<![\d.])[vV]?" + core + r"(?:\.0)*(?!\.?\d)")


def fetch_text(url, timeout=20):
    opener = build_opener(HTTPSOnlyRedirect())
    req = Request(url, headers={
        "User-Agent": BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/json,*/*;q=0.8",
    })
    with opener.open(req, timeout=timeout) as resp:
        return resp.read(3 * 1024 * 1024).decode("utf-8", errors="ignore")


def fetch_official_info():
    data = json.loads(fetch_text(OFFICIAL_VERSION_API, timeout=20))
    pc = data.get("pc") or {}
    android = data.get("android") or data.get("mobile") or pc
    pc_ver = normalize_version(pc.get("version"))
    apk_ver = normalize_version(android.get("version")) or pc_ver
    return {
        "pc_version": pc_ver,
        "pc_url": str(pc.get("url") or "").strip(),
        "android_version": apk_ver,
        "android_url": str(android.get("url") or "").strip(),
    }


def extract_shares(text):
    found = []
    seen = set()
    if not text:
        return found
    for m in SHARE_RE.finditer(text):
        pwd_id = m.group(1)
        if pwd_id in seen:
            continue
        seen.add(pwd_id)
        tail = text[m.start(): m.start() + 160]
        pm = PASSCODE_RE.search(tail)
        passcode = pm.group(1) if pm else ""
        found.append((pwd_id, passcode))
    return found


def score_file_name(name, ver_re, platform):
    if not name:
        return -1
    lower = name.lower()
    if platform == "android":
        if not lower.endswith(".apk"):
            return -1
        if any(k in lower for k in APK_EXCLUDES):
            return -1
        score = 1
        if ver_re.search(name):
            score += 10
        if "杂交版" in name or "杂交重制" in name or "pvz" in lower:
            score += 3
        if "android" in lower or "安卓" in name or "手机" in name:
            score += 1
        if "补丁" in name or "增量" in name or "patch" in lower:
            score -= 5
        return score
    else:
        if not lower.endswith(".zip"):
            return -1
        if any(k in lower for k in WIN_EXCLUDES):
            return -1
        score = 1
        if ver_re.search(name):
            score += 10
        if "杂交版" in name or "杂交重制" in name:
            score += 3
        if "pc" in lower or "电脑" in name:
            score += 1
        if "补丁" in name or "增量" in name or "patch" in lower:
            score -= 5
        return score


class QuarkClient:
    def __init__(self, cookie_str):
        jar = CookieJar()
        if cookie_str:
            sc = SimpleCookie()
            sc.load(cookie_str)
            for name, morsel in sc.items():
                jar.set_cookie(Cookie(
                    0, name, morsel.value, None, False, ".quark.cn",
                    True, True, "/", True, True, None, True, None, None, {}, False,
                ))
        self.opener = build_opener(HTTPCookieProcessor(jar), HTTPSOnlyRedirect())

    def get_nickname(self):
        req = Request(
            "https://pan.quark.cn/account/info?fr=pc&platform=pc",
            headers={"User-Agent": QUARK_UA, "Referer": "https://pan.quark.cn/"},
        )
        with self.opener.open(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        return (data.get("data") or {}).get("nickname") or ""

    def api(self, path, body=None, **query):
        query.update(pr="ucpro", fr="pc", uc_param_str="", __dt=1000, __t=int(time.time() * 1000))
        url = QUARK_API + path + "?" + urlencode(query)
        headers = {
            "User-Agent": QUARK_UA,
            "Referer": "https://pan.quark.cn/",
            "Origin": "https://pan.quark.cn",
            "Content-Type": "application/json",
        }
        payload_bytes = None if body is None else json.dumps(body).encode("utf-8")
        req = Request(url, data=payload_bytes, headers=headers)
        with self.opener.open(req, timeout=35) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="ignore"))
        code = raw.get("code", 0)
        status = raw.get("status", 200)
        if code != 0 or (isinstance(status, int) and status >= 400):
            msg = raw.get("message") or f"HTTP {status}"
            raise RuntimeError(f"Quark API {path} failed: code={code} status={status} msg={msg}")
        return raw.get("data")

    def poll_task(self, task_id, max_retries=60):
        for i in range(max_retries):
            data = self.api("task", task_id=task_id, retry_index=i)
            status = data.get("status")
            if status == 2:
                return data
            if status in (3, 4):
                raise RuntimeError(f"Quark task {task_id} failed: {data.get('message')}")
            time.sleep(0.6)
        raise RuntimeError(f"Quark task {task_id} timed out")

    def get_share_token(self, pwd_id, passcode=""):
        data = self.api("share/sharepage/token", {"pwd_id": pwd_id, "passcode": passcode or ""})
        stoken = (data or {}).get("stoken")
        if not stoken:
            raise RuntimeError(f"Share {pwd_id} invalid")
        return stoken, (data or {}).get("title") or ""

    def list_share(self, pwd_id, stoken, pdir_fid="0"):
        items = []
        for page in range(1, 10):
            data = self.api(
                "share/sharepage/detail",
                pwd_id=pwd_id,
                stoken=stoken,
                pdir_fid=pdir_fid,
                force=0,
                _page=page,
                _size=50,
                _fetch_banner=0,
                _fetch_share=0,
                _fetch_total=1,
            )
            batch = (data or {}).get("list") or []
            items.extend(batch)
            if len(batch) < 50:
                break
        return items

    def find_in_share(self, pwd_id, passcode, version, platform):
        stoken, title = self.get_share_token(pwd_id, passcode)
        ver_re = build_version_regex(version)
        best = None
        queue = deque([("0", 0)])
        listed = 0
        while queue and listed < 20:
            fid, depth = queue.popleft()
            listed += 1
            for item in self.list_share(pwd_id, stoken, fid):
                if item.get("dir"):
                    if depth < 2:
                        queue.append((item["fid"], depth + 1))
                    continue
                size = item.get("size") or 0
                if size <= 0 or size > MAX_ARCHIVE_SIZE:
                    continue
                sc = score_file_name(item.get("file_name", ""), ver_re, platform)
                if sc >= 11:
                    cand = (sc, size, pwd_id, stoken, item)
                    if best is None or (cand[0], cand[1]) > (best[0], best[1]):
                        best = cand
        return best

    def list_drive_dir(self, pdir_fid="0"):
        data = self.api(
            "file/sort",
            pdir_fid=pdir_fid,
            _page=1,
            _size=100,
            _fetch_total=1,
            _fetch_sub_dirs=0,
            _sort="file_type:asc,updated_at:desc",
        )
        return (data or {}).get("list") or []

    def ensure_folder(self, name, parent_fid="0"):
        for item in self.list_drive_dir(parent_fid):
            if item.get("dir") and item.get("file_name") == name:
                return item["fid"]
        data = self.api("file", {
            "pdir_fid": parent_fid,
            "file_name": name,
            "dir_path": "",
            "dir_init_lock": False,
        })
        return data["fid"]

    def save_to_dir(self, pwd_id, stoken, item, to_pdir_fid):
        # 避免重复转存同名且同大小的文件
        existing = self.list_drive_dir(to_pdir_fid)
        for ex in existing:
            if not ex.get("dir") and ex.get("file_name") == item.get("file_name") and ex.get("size") == item.get("size"):
                print(f"  已存在同名同大小文件，复用：{ex['file_name']} (fid={ex['fid']})")
                return ex["fid"]

        data = self.api(
            "share/sharepage/save",
            {
                "fid_list": [item["fid"]],
                "fid_token_list": [item["share_fid_token"]],
                "to_pdir_fid": to_pdir_fid,
                "pwd_id": pwd_id,
                "stoken": stoken,
                "pdir_fid": "0",
                "scene": "link",
            },
            app="clouddrive",
        )
        task_res = self.poll_task(data["task_id"])
        fids = (task_res.get("save_as") or {}).get("save_as_top_fids") or []
        if not fids:
            raise RuntimeError("Save completed without returned fid")
        return fids[0]

    def create_public_share(self, fid_list, title):
        data = self.api("share", {
            "fid_list": fid_list,
            "title": title,
            "url_type": 1,
            "expired_type": 1,
            "passcode": "",
        })
        task_res = self.poll_task(data["task_id"])
        share_id = task_res.get("share_id")
        if not share_id:
            raise RuntimeError("Share creation completed without share_id")
        pwd_data = self.api("share/password", {"share_id": share_id})
        share_url = (pwd_data or {}).get("share_url") or ""
        if not share_url:
            raise RuntimeError("Failed to get share_url")
        return share_url, (pwd_data or {}).get("passcode") or ""


def collect_official_shares(urls):
    found = []
    seen = set()
    for url in urls:
        if not url or not url.startswith("http"):
            continue
        direct = extract_shares(url)
        batch = direct
        if not batch:
            try:
                html = fetch_text(url, timeout=25)
                batch = extract_shares(html)
                print(f"从页面 {url} 解析到 {len(batch)} 个夸克分享")
            except Exception as ex:
                print(f"读取页面失败 {url}: {ex}")
                continue
        for pwd_id, passcode in batch:
            if pwd_id not in seen:
                seen.add(pwd_id)
                found.append((pwd_id, passcode))
    return found


def share_already_has_version(share_url, passcode, version):
    shares = extract_shares(share_url)
    if not shares:
        return False
    pwd_id, extracted_pwd = shares[0]
    pwd = passcode or extracted_pwd
    anon = QuarkClient("")
    try:
        has_win = anon.find_in_share(pwd_id, pwd, version, "windows") is not None
        has_apk = anon.find_in_share(pwd_id, pwd, version, "android") is not None
        print(f"检查已有分享 {share_url}: windows={has_win}, android={has_apk}")
        return has_win and has_apk
    except Exception as ex:
        print(f"检查已有分享失败：{ex}")
        return False


def main():
    force = os.getenv("FORCE_SYNC", "false").strip().lower() == "true"
    target_override = normalize_version(os.getenv("TARGET_VERSION", ""))

    if CATALOG_PATH.exists():
        catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    else:
        catalog = {"schemaVersion": 1, "updatedAt": "", "mod": {}, "game": {}}

    official = fetch_official_info()
    target_ver = target_override or official["pc_version"] or official["android_version"]
    if not target_ver:
        raise RuntimeError("无法获取官方游戏最新版本号")
    print(f"官方最新版本：PC={official['pc_version']} Android={official['android_version']} -> 目标版本={target_ver}")

    game_cfg = catalog.get("game") or {}
    cur_ver = normalize_version(game_cfg.get("latestVersion", ""))
    cur_share = str(game_cfg.get("shareUrl") or "").strip()
    cur_pwd = str(game_cfg.get("passcode") or "").strip()

    if not force and cur_ver == target_ver and cur_share and share_already_has_version(cur_share, cur_pwd, target_ver):
        print(f"v{target_ver} 已在作者夸克分享中就绪（{cur_share}），无需重复同步。")
        return 0

    cookie = os.getenv("QUARK_AUTHOR_COOKIE", "").strip()
    if not cookie:
        raise RuntimeError("缺少 QUARK_AUTHOR_COOKIE Secret，请在仓库 Settings -> Secrets 中配置作者夸克 Cookie。")

    quark = QuarkClient(cookie)
    nick = quark.get_nickname()
    if not nick:
        raise RuntimeError("QUARK_AUTHOR_COOKIE 登录态已失效，请在本机重新扫码登录后更新 GitHub Secret。")
    print(f"已验证作者夸克账号：{nick}")

    candidate_urls = [official["pc_url"], official["android_url"], OFFICIAL_DOWNLOADS_PAGE]
    official_shares = collect_official_shares(candidate_urls)
    if not official_shares:
        raise RuntimeError("未能从官方发布页/官网下载页提取到任何夸克分享链接")

    root_fid = quark.ensure_folder("植物大战僵尸杂交版游戏更新", "0")
    ver_folder_name = f"v{target_ver}"
    ver_fid = quark.ensure_folder(ver_folder_name, root_fid)

    saved_count = 0
    for plat in ("windows", "android"):
        best = None
        for pwd_id, pwd in official_shares[:16]:
            try:
                hit = quark.find_in_share(pwd_id, pwd, target_ver, plat)
                if hit and (best is None or (hit[0], hit[1]) > (best[0], best[1])):
                    best = hit
                    if best[0] >= 14:
                        break
            except Exception as ex:
                print(f"  跳过分享 {pwd_id} ({plat}): {ex}")
        if not best:
            print(f"  警告：未找到 v{target_ver} 的 {plat} 官方安装包")
            continue
        _, _, src_pwd_id, src_stoken, item = best
        print(f"  命中官方 {plat} 包：{item['file_name']}（{item['size'] / 1048576:.1f} MB，源分享 {src_pwd_id}）")
        saved_fid = quark.save_to_dir(src_pwd_id, src_stoken, item, ver_fid)
        print(f"  已秒转存至作者网盘「/植物大战僵尸杂交版游戏更新/{ver_folder_name}」(fid={saved_fid})")
        saved_count += 1

    if saved_count == 0:
        raise RuntimeError(f"未能转存任何 v{target_ver} 官方安装包")

    share_url, passcode = quark.create_public_share([ver_fid], f"植物大战僵尸杂交版 {ver_folder_name}")
    print(f"已生成作者永久夸克分享：{share_url}")

    # 校验新生成的分享可公开访问
    time.sleep(1.5)
    anon = QuarkClient("")
    stoken, title = anon.get_share_token(extract_shares(share_url)[0][0], passcode)
    listed = anon.list_share(extract_shares(share_url)[0][0], stoken, "0")
    if not listed:
        raise RuntimeError(f"新生成的分享 {share_url} 内容为空，中止更新清单")
    print(f"分享公开校验通过：标题「{title}」，顶层项数 {len(listed)}")

    catalog["schemaVersion"] = 1
    catalog["updatedAt"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    catalog["game"] = {
        "shareUrl": share_url,
        "passcode": passcode,
        "windowsShareUrl": "",
        "windowsPasscode": "",
        "androidShareUrl": "",
        "androidPasscode": "",
        "latestVersion": target_ver,
    }
    CATALOG_PATH.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("已更新 quark_update.json")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
