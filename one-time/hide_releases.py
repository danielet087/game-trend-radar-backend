"""把已經公開的 release 改成草稿：只有能寫入 repo 的帳號看得到。不刪任何東西，可以改回來。

在雲端討論串裡跑（gh 已經登入）：
  python 轉成草稿.py steam  status             還公開幾份、草稿幾份
  python 轉成草稿.py steam  hide 2026-10-15    先試最舊的一份
  python 轉成草稿.py steam  verify 2026-10-15  登入身分下載回來，核對檢查碼，檔案放在 ./verify-…
  python 轉成草稿.py steam  hide past          今天以前的全部（舊到新，遇到任何一份不對就停）
  python 轉成草稿.py steam  hide all           連今天的也改。新程式合併之後才能用
  python 轉成草稿.py steam  show 2026-10-15    退路：改回公開
  Twitch 用 twitch 和月份，例如 twitch hide 2026-09；past 是這個月以前的全部
每次改之前都把原本的樣子記到 ./轉換紀錄.jsonl。
"""
import hashlib, json, subprocess, sys, time
from pathlib import Path
from urllib.parse import quote

KINDS = {"steam": ("danielet087/game-trend-radar-backend", "radar-storage-v1-"),
         "twitch": ("danielet087/game-trend-radar-twitch-backend", "twitch-history-")}


def gh(*args, text=True):
    return subprocess.run(["gh", "api", *args], check=True, capture_output=True, text=text).stdout


def releases(repo, prefix):
    lines = gh("--paginate", f"repos/{repo}/releases?per_page=50", "--jq", ".[] | tojson").splitlines()
    return sorted((r for r in map(json.loads, lines) if r["tag_name"].startswith(prefix)), key=lambda r: r["tag_name"])


def facts(release):
    """改成草稿前後都不該變的部分。"""
    return {"id": release["id"], "tag_name": release["tag_name"], "name": release["name"],
            "body_sha256": hashlib.sha256((release["body"] or "").encode()).hexdigest(),
            "assets": sorted((a["id"], a["name"], a["size"], a.get("digest")) for a in release["assets"])}


def outside(url):
    """沒登入看得到嗎。只能用 github.com 的網頁網址：這裡用 curl 打 api.github.com 會自動帶擁有者的登入。"""
    return subprocess.run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "-I", url],
                          check=True, capture_output=True, text=True).stdout


def old_urls(repo, release):
    tag = quote(release["tag_name"])
    return [f"https://github.com/{repo}/releases/download/{tag}/{quote(a['name'])}" for a in release["assets"]]


def page_shows_release(repo, release):
    """The git tag stays, so its page still answers 200; it must not show the release (its files or notes)."""
    tag = quote(release["tag_name"])
    pages = [subprocess.run(["curl", "-sL", "--fail", f"https://github.com/{repo}/releases/{path}/{tag}"], check=True, capture_output=True, text=True).stdout
             for path in ("tag", "expanded_assets")]
    marks = [f"releases/download/{tag}/", "released this"]  # GitHub's own page links a manifest.json too
    return any(mark in page for page in pages for mark in marks)


def set_draft(repo, release, draft):
    before = facts(release)
    with open("轉換紀錄.jsonl", "a", encoding="utf-8") as log:
        log.write(json.dumps({"at": time.strftime("%FT%TZ", time.gmtime()), "repo": repo, "draft": draft, **before},
                             ensure_ascii=False) + "\n")
    gh("-X", "PATCH", f"repos/{repo}/releases/{release['id']}", "-F", f"draft={'true' if draft else 'false'}",
       "-f", "make_latest=false")
    after = json.loads(gh(f"repos/{repo}/releases/{release['id']}"))
    if after["draft"] is not draft or facts(after) != before:
        raise SystemExit(f"停：{release['tag_name']} 改完的內容跟原本不一樣，請先看 轉換紀錄.jsonl")
    want = {"404"} if draft else {"200", "302"}
    for attempt in range(6):
        seen = {url: outside(url) for url in old_urls(repo, release)}
        if set(seen.values()) <= want and page_shows_release(repo, release) is not draft:
            print(("已藏起來" if draft else "已改回公開"), release["tag_name"], "檔案", len(before["assets"]), "個，沒登入時", sorted(set(seen.values())))
            return
        time.sleep(10)
    raise SystemExit(f"停：{release['tag_name']} 沒登入時的狀態不對：{seen}")


def verify(repo, release):
    folder = Path(f"verify-{release['tag_name']}")
    folder.mkdir()
    for asset in release["assets"]:
        raw = gh("-H", "Accept: application/octet-stream", f"repos/{repo}/releases/assets/{asset['id']}", text=False)
        if "sha256:" + hashlib.sha256(raw).hexdigest() != asset["digest"]:
            raise SystemExit(f"停：{asset['name']} 下載回來的檢查碼不對")
        (folder / asset["name"]).write_bytes(raw)
    print("下載回來的檔案檢查碼都對，草稿：", release["draft"], "，放在", folder)


def main(kind, action, which=None):
    repo, prefix = KINDS[kind]
    found = releases(repo, prefix)
    public = [r for r in found if not r["draft"]]
    if action == "status":
        print(f"{repo}：公開 {len(public)} 份，草稿 {len(found) - len(public)} 份")
        for tag in sorted({r["tag_name"] for r in found if sum(o["tag_name"] == r["tag_name"] for o in found) > 1}):
            print("注意：同名的不只一份", tag)
        return
    if which == "past":
        now = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 8 * 3600))[:10 if kind == "steam" else 7]
        chosen = [r for r in public if r["tag_name"] < prefix + now]
    else:
        chosen = public if which == "all" else [r for r in found if r["tag_name"] == prefix + which]
    if not chosen:
        raise SystemExit("沒有符合的 release")
    for release in chosen:
        if action == "verify":
            verify(repo, release)
        elif release["draft"] is (action == "hide"):
            print("本來就是了", release["tag_name"])
        else:
            set_draft(repo, release, action == "hide")
            time.sleep(1)


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4) or sys.argv[1] not in KINDS or sys.argv[2] not in ("status", "hide", "show", "verify") \
            or (sys.argv[2] != "status" and len(sys.argv) != 4) or (sys.argv[2] in ("show", "verify") and sys.argv[3] in ("all", "past")):
        raise SystemExit(__doc__)
    main(*sys.argv[1:])
