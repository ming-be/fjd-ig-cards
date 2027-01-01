"""GitHub Actions 에서 도는 발행 스크립트 — 예약 시각이 된 게시물을 Instagram 에 올린다 (파이썬 표준 라이브러리만).

queue/<id>.json   예약 정보 {id, kind: reel|carousel, publish_at(UTC ISO), caption, media: [경로…], cover, first_comment}
queue/<id>/…      영상·사진 (발행이 끝나면 지운다)
claims/<id>.json  "발행 시작" 표시. 인스타에 올리기 전에 먼저 GitHub 에 남긴다 (정리가 실패해도 두 번 올리지 않게)
published/<id>.json  결과 기록 {status: published|failed, permalink, media_id, published_at, error}

순서: 최신 main 받기 → 발행 시작 표시 올리기 → 인스타 발행 → 결과 기록·파일 삭제를 올리기.
표시를 올리지 못하면 발행하지 않는다. 표시만 남아 있으면 앞 실행이 중간에 끊긴 것이므로 다시 올리지 않고
인스타에 글이 있는지만 찾아본다. 있으면 published, 없으면 failed(사람이 확인)로 남긴다.

영상·사진 주소는 발행 직전 main 의 커밋 번호가 들어간 raw.githubusercontent.com 주소를 쓴다
(캐시 때문에 옛 파일이 넘어가지 않게). 인스타에 '발행' 요청을 보내기 전의 실패만 다음 실행에서 한 번 더 해 보고, 그래도 안 되면 failed 로 남긴다.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://graph.instagram.com"
ROOT = Path(__file__).resolve().parent.parent
QUEUE, DONE, CLAIM = ROOT / "queue", ROOT / "published", ROOT / "claims"
TOKEN = os.environ.get("IG_ACCESS_TOKEN", "")
UID = os.environ.get("IG_USER_ID", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
SHA = ""                   # 발행 직전 main 의 커밋 (main() 에서 채움)
MAX_TRIES = 2
PUSH_TRIES = 5
PUSH_WAIT_S = 5


class Unsure(RuntimeError):
    """발행 요청을 보낸 뒤의 실패 — 올라갔는지 알 수 없으므로 다시 올리지 않는다."""


def log(msg: str) -> None:
    print(msg, flush=True)


def call(method: str, path: str, **params) -> dict:
    params["access_token"] = TOKEN
    data = urllib.parse.urlencode(params).encode()
    url = f"{API}/{path}"
    if method == "GET":
        url, data = f"{url}?{data.decode()}", None
    req = urllib.request.Request(url, data=data, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"Instagram API {exc.code}: {body[:400]}") from exc


def raw(rel: str) -> str:
    return f"https://raw.githubusercontent.com/{REPO}/{SHA}/{urllib.parse.quote(rel)}"


def wait_ready(container: str, limit_s: int = 600) -> None:
    """영상·캐러셀은 Instagram 이 처리할 시간이 필요하다 (FINISHED 가 될 때까지)."""
    start = time.time()
    while time.time() - start < limit_s:
        st = call("GET", container, fields="status_code,status").get("status_code")
        if st == "FINISHED":
            return
        if st in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram 이 파일을 처리하지 못함: {st}")
        time.sleep(8)
    raise RuntimeError("Instagram 처리 시간이 너무 김")


def publish(entry: dict) -> dict:
    caption = entry.get("caption", "")
    if entry["kind"] == "reel":
        p = {"media_type": "REELS", "video_url": raw(entry["media"][0]), "caption": caption, "share_to_feed": "true"}
        if entry.get("cover"):
            p["cover_url"] = raw(entry["cover"])
        container = call("POST", f"{UID}/media", **p)["id"]
        log("  릴스 등록, 처리 기다리는 중…")
        wait_ready(container)
    elif len(entry["media"]) == 1:          # 한 장짜리 (새해 인사 카드)
        container = call("POST", f"{UID}/media", image_url=raw(entry["media"][0]), caption=caption)["id"]
        wait_ready(container, 180)
    else:
        children = []
        for i, m in enumerate(entry["media"][:10], 1):
            c = call("POST", f"{UID}/media", image_url=raw(m), is_carousel_item="true")["id"]
            children.append(c)
            log(f"  사진 {i}/{len(entry['media'])} 등록")
        for c in children:
            wait_ready(c, 180)
        container = call("POST", f"{UID}/media", media_type="CAROUSEL", children=",".join(children),
                         caption=caption)["id"]
        wait_ready(container, 300)
    try:
        media_id = call("POST", f"{UID}/media_publish", creation_id=container)["id"]
    except Exception as exc:  # noqa: BLE001
        raise Unsure(str(exc)) from exc
    try:
        info = call("GET", media_id, fields="id,permalink,timestamp")
    except Exception as exc:  # noqa: BLE001 — 이미 올라갔다. 주소를 못 받아도 발행 성공이다
        log(f"  주소 조회 실패: {exc}")
        info = {}
    if entry.get("first_comment"):
        try:
            call("POST", f"{media_id}/comments", message=entry["first_comment"])
        except Exception as exc:  # noqa: BLE001 — 첫 댓글 실패로 발행을 실패 처리하지 않는다
            log(f"  첫 댓글 실패: {exc}")
    return {"media_id": media_id, "permalink": info.get("permalink", ""), "timestamp": info.get("timestamp", "")}


def find_posted(entry: dict, since: str) -> dict | None:
    """발행 시작 뒤 인스타에 올라간 글 중 캡션이 같은 것을 찾는다."""
    start = datetime.fromisoformat(since).timestamp() - 60
    for m in call("GET", f"{UID}/media", fields="id,caption,permalink,timestamp", limit=25).get("data", []):
        if (m.get("caption") or "").strip() != entry.get("caption", "").strip():
            continue
        if datetime.strptime(m["timestamp"], "%Y-%m-%dT%H:%M:%S%z").timestamp() >= start:
            return {"media_id": m["id"], "permalink": m.get("permalink", ""), "timestamp": m["timestamp"]}
    return None


# ── 저장소 ──────────────────────────────────────────────────────────

def git(*args: str) -> str:
    p = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, timeout=600)
    out = (p.stdout + p.stderr).decode("utf-8", "replace")
    if p.returncode:
        raise RuntimeError(f"git {args[0]} 실패: {out[-300:]}")
    return out.strip()


def latest() -> str:
    """원격 main 과 똑같이 맞추고 그 커밋 번호를 돌려준다."""
    git("fetch", "-q", "--depth=1", "origin", "+refs/heads/main:refs/remotes/origin/main")
    git("checkout", "-q", "-f", "-B", "main", "refs/remotes/origin/main")
    git("clean", "-q", "-fd")
    return git("rev-parse", "HEAD")


def save(change, message: str, squash: bool = False) -> bool:
    """원격 최신 상태에 change() 를 적용해 올린다. 그 사이 원격이 바뀌었으면 다시 받아서 한다.
    squash=True 면 기록을 하나로 줄인다 (지난 영상이 쌓이지 않게). 이때도 원격이 그대로일 때만 덮어쓴다."""
    for n in range(PUSH_TRIES):
        try:
            base = latest()
            change()
            git("add", "-A")
            if not git("status", "--porcelain"):
                return True
            if squash:
                git("checkout", "-q", "--orphan", f"clean{n}")
                git("commit", "-q", "-m", message)
                git("push", "-q", f"--force-with-lease=refs/heads/main:{base}", "origin", "HEAD:refs/heads/main")
            else:
                git("commit", "-q", "-m", message)
                git("push", "-q", "origin", "HEAD:refs/heads/main")
            return True
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            log(f"  저장소 올리기 {n + 1}/{PUSH_TRIES}: {exc}")
            time.sleep(PUSH_WAIT_S)
    return False


def write(f: Path, data: dict) -> None:
    f.parent.mkdir(exist_ok=True)
    f.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def finish(pid: str, rec: dict) -> bool:
    """결과를 남기고 대기열·표시를 치운다."""
    def change() -> None:
        write(DONE / f"{pid}.json", rec)
        (QUEUE / f"{pid}.json").unlink(missing_ok=True)
        (CLAIM / f"{pid}.json").unlink(missing_ok=True)
        shutil.rmtree(QUEUE / pid, ignore_errors=True)
    return save(change, f"발행 후 정리 {pid} {now_iso()}", squash=True)


def settle(e: dict, since: str, why: str) -> dict:
    """올라갔는지 모를 때: 인스타에서 찾아보고 결과를 정한다. 다시 올리지는 않는다."""
    base = {k: e.get(k) for k in ("id", "kind", "publish_at")}
    for _ in range(3):
        found = find_posted(e, since)            # 조회 자체가 실패하면 표시를 남긴 채 끝낸다 (다음 실행이 다시 확인)
        if found:
            return {**base, **found, "status": "published", "published_at": now_iso()}
        time.sleep(PUSH_WAIT_S)
    return {**base, "status": "failed", "failed_at": now_iso(),
            "error": f"올라갔는지 확인 필요 (자동으로 다시 올리지 않음): {why}"[:500]}


def main() -> int:
    global SHA
    if not any(QUEUE.glob("*.json")) and not any(CLAIM.glob("*.json")):
        log("예약 없음")                      # 비어 있으면 조용히 끝낸다 (15분마다 실패 메일이 가지 않게)
        return 0
    if not (TOKEN and UID and REPO):
        log("설정 부족: IG_ACCESS_TOKEN / IG_USER_ID 비밀값 또는 GitHub 환경 변수가 없습니다.")
        return 1
    git("config", "user.name", "fjd-ig-auto")
    git("config", "user.email", "actions@users.noreply.github.com")
    SHA = latest()                             # 늦게 시작한 실행이 옛 대기열을 보지 않게 항상 최신으로

    for f in sorted(CLAIM.glob("*.json")):     # 앞 실행이 중간에 끊긴 것
        c = json.loads(f.read_text(encoding="utf-8"))
        log(f"중간에 끊긴 발행 확인: {f.stem}")
        rec = settle(c["entry"], c["started_at"], "앞 실행이 중간에 끊김")
        log(f"  결과: {rec['status']}")
        return 0 if finish(f.stem, rec) else 1

    now, due = datetime.now(timezone.utc), []
    for f in sorted(QUEUE.glob("*.json")):
        e = json.loads(f.read_text(encoding="utf-8"))
        if datetime.fromisoformat(e["publish_at"].replace("Z", "+00:00")) <= now:
            due.append(e)
    log(f"예약 {len(list(QUEUE.glob('*.json')))}건 중 지금 올릴 것 {len(due)}건")
    if not due:
        return 0
    e = due[0]                                 # 한 번에 한 건 (인스타가 몰아 올리기를 싫어함)
    pid = e["id"]
    old = DONE / f"{pid}.json"
    if old.exists():
        rec = json.loads(old.read_text(encoding="utf-8"))
        if rec.get("status") == "published":
            log(f"이미 발행된 글이라 올리지 않고 대기열만 치움: {pid}")
            return 0 if finish(pid, rec) else 1

    started, want = now_iso(), json.dumps(e, sort_keys=True)

    class Changed(Exception):
        pass

    def claim() -> None:
        global SHA
        f = QUEUE / f"{pid}.json"
        if not f.exists() or json.dumps(json.loads(f.read_text(encoding="utf-8")), sort_keys=True) != want:
            raise Changed                      # 그 사이 예약이 내려갔거나 바뀜
        SHA = git("rev-parse", "HEAD")
        write(CLAIM / f"{pid}.json", {"entry": e, "started_at": started, "run": os.environ.get("GITHUB_RUN_ID", "")})

    log(f"발행: {pid} ({e['kind']})")
    try:
        if not save(claim, f"발행 시작 {pid}"):
            log("  발행 시작 표시를 올리지 못해 이번에는 올리지 않음")
            return 1
    except Changed:
        log("  예약이 바뀌어 이번에는 올리지 않음")
        return 0

    rec = {"id": pid, "kind": e["kind"], "publish_at": e["publish_at"]}
    try:
        rec.update(publish(e), status="published", published_at=now_iso())
        log(f"  완료: {rec.get('permalink')}")
    except Unsure as exc:
        log(f"  발행 요청 뒤 실패, 올라갔는지 확인: {exc}")
        rec = settle(e, started, str(exc))
    except Exception as exc:  # noqa: BLE001 — 발행 요청 전의 실패: 올라가지 않은 것이 확실하다
        e["tries"] = int(e.get("tries", 0)) + 1
        log(f"  실패 ({e['tries']}/{MAX_TRIES}): {exc}")
        if e["tries"] < MAX_TRIES:
            def retry() -> None:
                write(QUEUE / f"{pid}.json", e)
                (CLAIM / f"{pid}.json").unlink(missing_ok=True)
            return 0 if save(retry, f"발행 다시 시도 예정 {pid}") else 1
        rec.update(status="failed", error=str(exc)[:500], failed_at=now_iso())
    return 0 if finish(pid, rec) else 1        # 정리에 실패하면 표시가 남아 다음 실행이 다시 올리지 않는다


if __name__ == "__main__":
    sys.exit(main())
