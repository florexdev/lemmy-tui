#!/usr/bin/env python3
"""lemmy-tui — lemmy.world (ve diğer Lemmy sunucuları) için terminal istemcisi."""
import argparse
import io
import json
import os
import re
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx
from PIL import Image as PILImage
from rich.console import Group
from rich.markdown import Markdown
from rich.text import Text
from textual.app import App
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual_image.widget import Image
from textual.widgets import Footer, Header, Input, Label, ListItem, ListView, Static, TextArea

CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "lemmy-tui" / "config.json"
SORTS = ["Hot", "Active", "New", "TopDay", "TopWeek", "TopMonth", "TopYear", "TopAll", "MostComments", "NewComments"]
CSORTS = ["Hot", "Top", "New", "Old", "Controversial"]


# ───────────────────────── config ─────────────────────────
def load_cfg():
    try:
        return json.loads(CONFIG.read_text())
    except Exception:
        return {}


def save_cfg(cfg):
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg))
    CONFIG.chmod(0o600)


# ───────────────────────── API ─────────────────────────
class Lemmy:
    def __init__(self, instance, ver="v3", jwt=None):
        self.instance, self.jwt = instance, jwt
        self.base = f"https://{instance}/api/{ver}"
        self.http = httpx.AsyncClient(timeout=20, headers={"User-Agent": "lemmy-tui/0.1"})

    def _h(self):
        return {"Authorization": f"Bearer {self.jwt}"} if self.jwt else {}

    async def _send(self, method, path, **kw):
        r = await self.http.request(method, self.base + path, headers=self._h(), **kw)
        if r.status_code >= 400:
            try:
                msg = r.json().get("error", r.text)
            except Exception:
                msg = r.text[:200]
            raise RuntimeError(f"{r.status_code}: {msg}")
        return r.json()

    async def get(self, path, **params):
        return await self._send("GET", path, params={k: v for k, v in params.items() if v is not None})

    async def post(self, path, **body):
        return await self._send("POST", path, json={k: v for k, v in body.items() if v is not None})

    async def login(self, user, pw, totp=None):
        r = await self.post("/user/login", username_or_email=user, password=pw, totp_2fa_token=totp or None)
        self.jwt = r.get("jwt")
        if not self.jwt:
            raise RuntimeError("Giriş başarısız (jwt yok)")
        return self.jwt

    async def posts(self, type_="All", sort="Hot", page=1, community=None):
        return await self.get("/post/list", type_=type_, sort=sort, page=page, limit=25, community_name=community)

    async def search(self, q, page=1):
        return await self.get("/search", q=q, type_="Posts", sort="TopAll", page=page, limit=25)

    async def post_detail(self, pid):
        return await self.get("/post", id=pid)

    async def comments(self, pid, sort="Hot"):
        return await self.get("/comment/list", post_id=pid, sort=sort, type_="All", max_depth=8, limit=300)

    async def vote_post(self, pid, score):
        return (await self.post("/post/like", post_id=pid, score=score))["post_view"]

    async def vote_comment(self, cid, score):
        return (await self.post("/comment/like", comment_id=cid, score=score))["comment_view"]

    async def save_post(self, pid, save):
        return (await self.post("/post/save", post_id=pid, save=save))["post_view"]

    async def create_comment(self, content, pid, parent=None):
        return await self.post("/comment", content=content, post_id=pid, parent_id=parent)

    async def community(self, name):
        return await self.get("/community", name=name)

    async def create_post(self, community, title, url, body):
        cid = (await self.community(community))["community_view"]["community"]["id"]
        return await self.post("/post", name=title, community_id=cid, url=url or None, body=body or None)

    async def follow(self, cid, follow):
        return await self.post("/community/follow", community_id=cid, follow=follow)

    async def subscribed(self):
        return (await self.get("/community/list", type_="Subscribed", sort="Active", limit=50))["communities"]


# ───────────────────────── yardımcılar ─────────────────────────
def ago(s):
    try:
        d = datetime.fromisoformat(re.sub(r"\.\d+", "", s).replace("Z", "+00:00"))
    except Exception:
        return ""
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    sec = int((datetime.now(timezone.utc) - d).total_seconds())
    for n, u in ((86400 * 365, "y"), (86400 * 30, "ay"), (86400, "g"), (3600, "sa"), (60, "dk")):
        if sec >= n:
            return f"{sec // n}{u}"
    return "şimdi"


def cname(c):
    host = urlparse(c.get("actor_id", "")).hostname or ""
    return f"c/{c['name']}@{host}" if host else f"c/{c['name']}"


def uname(u):
    host = urlparse(u.get("actor_id", "")).hostname or ""
    return f"{u['name']}@{host}" if host else u["name"]


def vote_bits(v, score):
    if v == 1:
        return Text(f"▲ {score:<5}", "bold #ff4500")
    if v == -1:
        return Text(f"▼ {score:<5}", "bold #7193ff")
    return Text(f"• {score:<5}", "dim")


def post_head(pv):
    p, c = pv["post"], pv["counts"]
    t = vote_bits(pv.get("my_vote") or 0, c["score"])
    t.append(p["name"], "bold")
    if pv.get("saved"):
        t.append("  ★", "yellow")
    if image_url(pv):
        t.append("  🖼", "magenta")
    if p.get("nsfw"):
        t.append("  NSFW", "bold red")
    t.append("\n        ")
    t.append(cname(pv["community"]), "cyan")
    t.append(f" · {uname(pv['creator'])} · {c['comments']} yorum · {ago(p['published'])}", "dim")
    return t


IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")


def image_url(pv):
    """Gönderiden gösterilecek görsel URL'sini bul (önce asıl görsel, yoksa küçük resim)."""
    p = pv["post"]
    u = p.get("url") or ""
    is_img = (p.get("url_content_type") or "").startswith("image") or urlparse(u).path.lower().endswith(IMG_EXT)
    url = u if is_img else p.get("thumbnail_url")
    if url and "/pictrs/image/" in url and "format=" not in url:
        url += ("&" if "?" in url else "?") + "format=jpg&thumbnail=1600"
    return url


def order_comments(comments):
    kids = {}
    for c in comments:
        path = c["comment"]["path"].split(".")
        kids.setdefault(path[-2], []).append(c)
    out = []

    def walk(pid, depth):
        for c in kids.get(pid, []):
            out.append((c, depth))
            walk(str(c["comment"]["id"]), depth + 1)

    walk("0", 0)
    return out


# ───────────────────────── widget'lar ─────────────────────────
class VList(ListView):
    BINDINGS = [Binding("j", "cursor_down", show=False), Binding("k", "cursor_up", show=False)]


class FeedItem(ListItem):
    def __init__(self, label, feed):
        super().__init__(Label(label))
        self.feed = feed


class PostItem(ListItem):
    def __init__(self, pv):
        super().__init__(Static(post_head(pv)))
        self.pv = pv

    def refresh_view(self):
        self.query_one(Static).update(post_head(self.pv))


class HeaderItem(ListItem):
    def __init__(self, pv):
        super().__init__(Static(self.render_pv(pv)))
        self.pv = pv
        self.kind = "post"

    @staticmethod
    def render_pv(pv):
        p = pv["post"]
        parts = [post_head(pv)]
        if p.get("url"):
            parts.append(Text(f"\n🔗 {p['url']}", "underline blue"))
        if p.get("body"):
            parts.append(Text(""))
            parts.append(Markdown(p["body"]))
        return Group(*parts)

    def refresh_view(self):
        self.query_one(Static).update(self.render_pv(self.pv))


class CommentItem(ListItem):
    def __init__(self, cv, depth):
        super().__init__(Static(self.render_cv(cv)))
        self.cv, self.depth, self.kind = cv, depth, "comment"
        self.styles.margin = (0, 0, 0, min(depth, 8) * 2)

    @staticmethod
    def render_cv(cv):
        c, cnt = cv["comment"], cv["counts"]
        h = vote_bits(cv.get("my_vote") or 0, cnt["score"])
        h.append(uname(cv["creator"]), "bold cyan")
        h.append(f" · {ago(c['published'])}", "dim")
        body = "[silindi]" if c.get("deleted") or c.get("removed") else c["content"]
        return Group(h, Markdown(body))

    def refresh_view(self):
        self.query_one(Static).update(self.render_cv(self.cv))


class Form(ModalScreen):
    """Basit form: tek satırlık alanlar + isteğe bağlı çok satırlı gövde."""

    DEFAULT_CSS = """
    Form { align: center middle; }
    Form > Vertical { width: 80; height: auto; max-height: 90%; border: thick $primary;
                      background: $surface; padding: 1 2; }
    Form TextArea { height: 10; }
    Form .hint { color: $text-muted; margin-top: 1; }
    """
    BINDINGS = [("escape", "cancel", "İptal"), ("ctrl+s", "submit", "Gönder")]

    def __init__(self, heading, fields=(), body=None, initial=None):
        super().__init__()
        self.heading, self.fields, self.body, self.initial = heading, fields, body, initial or {}

    def compose(self):
        with Vertical():
            yield Label(f"[b]{self.heading}[/b]")
            for key, label, secret in self.fields:
                yield Label(label)
                yield Input(value=self.initial.get(key, ""), password=secret, id=f"f_{key}")
            if self.body:
                yield Label(self.body)
                yield TextArea(id="body")
            yield Label("Enter/Ctrl+S gönder · Esc iptal", classes="hint")

    def on_input_submitted(self, _):
        if not self.body:
            self.action_submit()

    def action_submit(self):
        out = {k: self.query_one(f"#f_{k}", Input).value.strip() for k, _, _ in self.fields}
        if self.body:
            out["body"] = self.query_one("#body", TextArea).text.strip()
        self.dismiss(out)

    def action_cancel(self):
        self.dismiss(None)


class ImageModal(ModalScreen):
    DEFAULT_CSS = """
    ImageModal { align: center middle; background: $background 90%; }
    ImageModal Image { width: 100%; height: 1fr; }
    ImageModal Label { dock: bottom; color: $text-muted; }
    """
    BINDINGS = [("escape", "close", "Kapat"), ("q", "close", "Kapat"), ("i", "close", "Kapat")]

    def __init__(self, url):
        super().__init__()
        self.url = url

    def compose(self):
        yield Label("Yükleniyor…", id="msg")

    async def on_mount(self):
        try:
            r = await self.app.api.http.get(self.url, follow_redirects=True)
            r.raise_for_status()
            img = PILImage.open(io.BytesIO(r.content))
            img.load()
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGB")
        except Exception as e:
            self.app.notify(f"Görsel açılamadı: {e}", severity="error")
            return self.dismiss()
        await self.query_one("#msg").remove()
        await self.mount(Image(img), Label("Esc / i: kapat"))

    def action_close(self):
        self.dismiss()


# ───────────────────────── ekranlar ─────────────────────────
class Common:
    def err(self, e):
        self.app.notify(str(e), severity="error", timeout=6)

    def need_login(self):
        if not self.app.api.jwt:
            self.app.notify("Önce giriş yap (l)", severity="warning")
            return True
        return False

    def action_login(self):
        def done(r):
            return self._do_login(r)

        self.app.push_screen(
            Form("Giriş", [("user", "Kullanıcı adı / e-posta", False), ("pw", "Şifre", True), ("totp", "2FA kodu (varsa)", False)]),
            done,
        )

    async def _do_login(self, r):
        if not r or not r["user"]:
            return
        try:
            jwt = await self.app.api.login(r["user"], r["pw"], r["totp"])
        except Exception as e:
            return self.err(e)
        cfg = load_cfg()
        cfg.setdefault("jwt", {})[self.app.api.instance] = jwt
        save_cfg(cfg)
        self.app.notify("Giriş yapıldı ✓")
        if isinstance(self, MainScreen):
            await self.build_side()
            self.feed = {"type": "Subscribed", "community": None, "query": None}
            await self.reload()

    def action_image(self):
        if isinstance(self, MainScreen):
            item = self.query_one("#posts").highlighted_child
            pv = getattr(item, "pv", None)
        else:
            pv = self.pv
        url = image_url(pv) if pv else None
        if not url:
            return self.app.notify("Bu gönderide görsel yok", severity="warning")
        self.app.push_screen(ImageModal(url))

    def action_open(self):
        item = self.query_one("#posts" if isinstance(self, MainScreen) else "#thread").highlighted_child
        pv = getattr(item, "pv", None)
        if pv:
            webbrowser.open(pv["post"]["ap_id"])
        elif getattr(item, "cv", None):
            webbrowser.open(item.cv["comment"]["ap_id"])


class MainScreen(Common, Screen):
    BINDINGS = [
        Binding("q", "app.quit", "Çık"),
        Binding("u", "vote(1)", "▲"),
        Binding("d", "vote(-1)", "▼"),
        Binding("s", "sort", "Sırala"),
        Binding("m", "more", "Daha fazla"),
        Binding("n", "new_post", "Yeni gönderi"),
        Binding("S", "save", "Kaydet", show=False),
        Binding("f", "follow", "Abone ol", show=False),
        Binding("i", "image", "Görsel"),
        Binding("o", "open", "Tarayıcı", show=False),
        Binding("slash", "search", "Ara"),
        Binding("g", "goto", "Topluluk"),
        Binding("l", "login", "Giriş"),
        Binding("ctrl+r", "refresh", "Yenile", show=False),
        Binding("tab", "swap_focus", show=False),
    ]

    def __init__(self):
        super().__init__()
        self.feed = {"type": "All", "community": None, "query": None}
        self.sort, self.page = "Hot", 1

    def compose(self):
        yield Header()
        with Horizontal():
            yield VList(id="side")
            yield VList(id="posts")
        yield Footer()

    async def on_mount(self):
        self.query_one("#posts").focus()
        await self.build_side()
        if self.app.api.jwt:
            self.feed["type"] = "Subscribed"
        await self.reload()

    async def build_side(self):
        side = self.query_one("#side")
        await side.clear()
        items = [FeedItem("🏠 Abonelikler", {"type": "Subscribed"}), FeedItem("🏡 Yerel", {"type": "Local"}), FeedItem("🌐 Tümü", {"type": "All"})]
        if self.app.api.jwt:
            try:
                for c in await self.app.api.subscribed():
                    c = c["community"]
                    items.append(FeedItem(f"  {c['name']}", {"type": "All", "community": c["name"]}))
            except Exception as e:
                self.err(e)
        await side.extend(items)

    async def reload(self, more=False):
        self.page = self.page + 1 if more else 1
        f, api = self.feed, self.app.api
        try:
            if f.get("query"):
                r = await api.search(f["query"], self.page)
            else:
                r = await api.posts(f["type"], self.sort, self.page, f.get("community"))
        except Exception as e:
            self.page = max(1, self.page - 1)
            return self.err(e)
        lv = self.query_one("#posts")
        if not more:
            await lv.clear()
        await lv.extend([PostItem(p) for p in r["posts"]])
        if not more and r["posts"]:
            lv.index = 0
        where = f"ara: {f['query']}" if f.get("query") else (f"c/{f['community']}" if f.get("community") else f["type"])
        self.sub_title = f"{api.instance} · {where} · {self.sort}"

    async def on_list_view_selected(self, ev):
        if ev.list_view.id == "side":
            self.feed = {"type": "All", "community": None, "query": None, **ev.item.feed}
            await self.reload()
            self.query_one("#posts").focus()
        elif ev.list_view.id == "posts":
            self.app.push_screen(PostScreen(ev.item.pv))

    def cur(self):
        return self.query_one("#posts").highlighted_child

    def action_swap_focus(self):
        side, posts = self.query_one("#side"), self.query_one("#posts")
        (posts if side.has_focus else side).focus()

    async def action_vote(self, score):
        item = self.cur()
        if self.need_login() or not isinstance(item, PostItem):
            return
        cur = item.pv.get("my_vote") or 0
        try:
            item.pv = await self.app.api.vote_post(item.pv["post"]["id"], 0 if cur == score else score)
            item.refresh_view()
        except Exception as e:
            self.err(e)

    async def action_save(self):
        item = self.cur()
        if self.need_login() or not isinstance(item, PostItem):
            return
        try:
            item.pv = await self.app.api.save_post(item.pv["post"]["id"], not item.pv.get("saved"))
            item.refresh_view()
        except Exception as e:
            self.err(e)

    async def action_follow(self):
        item = self.cur()
        if self.need_login() or not isinstance(item, PostItem):
            return
        sub = item.pv.get("subscribed", "NotSubscribed") != "NotSubscribed"
        try:
            await self.app.api.follow(item.pv["community"]["id"], not sub)
            self.app.notify(("Abonelik kaldırıldı: " if sub else "Abone olundu: ") + item.pv["community"]["name"])
            await self.build_side()
        except Exception as e:
            self.err(e)

    async def action_sort(self):
        self.sort = SORTS[(SORTS.index(self.sort) + 1) % len(SORTS)]
        await self.reload()

    async def action_more(self):
        await self.reload(more=True)

    async def action_refresh(self):
        await self.reload()

    def action_search(self):
        def done(r):
            if r and r["q"]:
                self.feed = {"type": "All", "community": None, "query": r["q"]}
                return self.reload()

        self.app.push_screen(Form("Gönderi ara", [("q", "Aranacak kelime", False)]), done)

    def action_goto(self):
        def done(r):
            if r and r["name"]:
                self.feed = {"type": "All", "community": r["name"].removeprefix("c/"), "query": None}
                return self.reload()

        self.app.push_screen(Form("Topluluğa git", [("name", "Topluluk (ör. linux veya linux@lemmy.ml)", False)]), done)

    def action_new_post(self):
        if self.need_login():
            return

        async def done(r):
            if not r or not r["community"] or not r["title"]:
                return
            try:
                await self.app.api.create_post(r["community"].removeprefix("c/"), r["title"], r["url"], r["body"])
                self.app.notify("Gönderi oluşturuldu ✓")
                await self.reload()
            except Exception as e:
                self.err(e)

        init = {"community": self.feed.get("community") or ""}
        self.app.push_screen(
            Form("Yeni gönderi", [("community", "Topluluk", False), ("title", "Başlık", False), ("url", "URL (isteğe bağlı)", False)], body="Metin (Markdown)", initial=init),
            done,
        )


class PostScreen(Common, Screen):
    BINDINGS = [
        Binding("escape", "back", "Geri"),
        Binding("q", "back", show=False),
        Binding("u", "vote(1)", "▲"),
        Binding("d", "vote(-1)", "▼"),
        Binding("r", "reply", "Yanıtla"),
        Binding("s", "sort", "Sırala"),
        Binding("S", "save", "Kaydet", show=False),
        Binding("i", "image", "Görsel"),
        Binding("o", "open", "Tarayıcı", show=False),
        Binding("l", "login", "Giriş", show=False),
        Binding("ctrl+r", "refresh", "Yenile", show=False),
    ]

    def __init__(self, pv):
        super().__init__()
        self.pv, self.csort = pv, "Hot"

    def compose(self):
        yield Header()
        yield VList(id="thread")
        yield Footer()

    async def on_mount(self):
        await self.load()

    async def load(self):
        api, pid = self.app.api, self.pv["post"]["id"]
        try:
            self.pv = (await api.post_detail(pid))["post_view"]
            cs = (await api.comments(pid, self.csort))["comments"]
        except Exception as e:
            return self.err(e)
        lv = self.query_one("#thread")
        idx = lv.index or 0
        await lv.clear()
        await lv.extend([HeaderItem(self.pv)] + [CommentItem(c, d) for c, d in order_comments(cs)])
        lv.index = min(idx, len(lv) - 1)
        lv.focus()
        self.sub_title = f"{cname(self.pv['community'])} · yorumlar: {self.csort}"

    def action_back(self):
        self.app.pop_screen()

    async def action_refresh(self):
        await self.load()

    async def action_sort(self):
        self.csort = CSORTS[(CSORTS.index(self.csort) + 1) % len(CSORTS)]
        await self.load()

    async def action_vote(self, score):
        item = self.query_one("#thread").highlighted_child
        if self.need_login() or item is None:
            return
        api = self.app.api
        try:
            if item.kind == "post":
                cur = item.pv.get("my_vote") or 0
                item.pv = self.pv = await api.vote_post(item.pv["post"]["id"], 0 if cur == score else score)
            else:
                cur = item.cv.get("my_vote") or 0
                item.cv = await api.vote_comment(item.cv["comment"]["id"], 0 if cur == score else score)
            item.refresh_view()
        except Exception as e:
            self.err(e)

    async def action_save(self):
        if self.need_login():
            return
        try:
            self.pv = await self.app.api.save_post(self.pv["post"]["id"], not self.pv.get("saved"))
            self.app.notify("Kaydedildi ★" if self.pv.get("saved") else "Kayıt kaldırıldı")
        except Exception as e:
            self.err(e)

    def action_reply(self):
        if self.need_login():
            return
        item = self.query_one("#thread").highlighted_child
        parent = item.cv["comment"]["id"] if getattr(item, "kind", "") == "comment" else None

        async def done(r):
            if not r or not r["body"]:
                return
            try:
                await self.app.api.create_comment(r["body"], self.pv["post"]["id"], parent)
                self.app.notify("Yorum gönderildi ✓")
                await self.load()
            except Exception as e:
                self.err(e)

        self.app.push_screen(Form("Yanıtla" if parent else "Yorum yaz", body="Yorum (Markdown)"), done)


# ───────────────────────── uygulama ─────────────────────────
class LemmyTUI(App):
    TITLE = "lemmy-tui"
    BINDINGS = [("ctrl+q", "quit", "Çık")]
    CSS = """
    #side { width: 28; border-right: tall $primary-darken-2; }
    VList { height: 1fr; }
    ListItem { padding: 0 1; }
    """

    def __init__(self, instance, ver):
        super().__init__()
        jwt = load_cfg().get("jwt", {}).get(instance)
        self.api = Lemmy(instance, ver, jwt)

    def on_mount(self):
        self.push_screen(MainScreen())


def main():
    ap = argparse.ArgumentParser(description="Lemmy için terminal istemcisi")
    ap.add_argument("-i", "--instance", default=os.environ.get("LEMMY_INSTANCE", "lemmy.world"))
    ap.add_argument("--api", default=os.environ.get("LEMMY_API", "v3"), help="API sürümü (v3, v4)")
    a = ap.parse_args()
    LemmyTUI(a.instance, a.api).run()


if __name__ == "__main__":
    main()
