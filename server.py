# -*- coding: utf-8 -*-
"""Scrapling Mini - 参考 D4Vinci/Scrapling 的本地网页抓取小工具后端。

仅监听 127.0.0.1，提供四种抓取模式：
  general   - 通用网页抓取（CSS/XPath + 文本/HTML/Markdown/链接）
  markdown  - 文章正文转干净 Markdown
  table     - 列表 / 表格结构化数据提取
  framework - 通用抓取框架（自定义字段 + 自动翻页）
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import re
import socket
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urljoin, urlparse

from lxml import html as lxml_html
from scrapling.parser import Selector
from scrapling.fetchers import Fetcher

BASE_DIR = Path(__file__).resolve().parent
MAX_BODY_BYTES = 1024 * 1024
NOISE_TAGS = {"script", "style", "noscript", "nav", "header", "footer",
              "aside", "form", "iframe", "svg", "canvas", "button", "select"}
NOISE_PATTERN = re.compile(
    r"(^|[-_\s])(ad|ads|advert|advertisement|banner|sidebar|comment|comments|"
    r"popup|modal|cookie|consent|share|social|related|recommend|footer|header|"
    r"navbar|menu|breadcrumb|pagination|newsletter|promo|sponsor)([-_\s]|$)",
    re.IGNORECASE,
)
AUTO_CONTENT_SELECTORS = [
    "article", "main", '[role="main"]', ".post-content", ".article-content",
    ".article-body", ".entry-content", ".content-body", "#content", "#main",
    ".markdown-body", ".article", ".post",
]


def clean_text(value: str) -> str:
    if not isinstance(value, str):
        value = str(value or "")
    value = value.replace("\u00a0", " ").replace("\r\n", "\n").replace("\r", "\n")
    value = re.sub(r"[ \t\f\v]+", " ", value)
    value = re.sub(r"\n[ \t]*\n[ \t]*\n+", "\n\n", value)
    return "\n".join(line.strip() for line in value.split("\n")).strip()


def validate_url(raw: str, allow_local: bool = False) -> str:
    url = (raw or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("请输入以 http:// 或 https:// 开头的完整网址")
    if not allow_local:
        host = parsed.hostname
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
        except socket.gaierror as exc:
            raise ValueError(f"无法解析域名 {host}：{exc}") from exc
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if (ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
                raise ValueError("出于安全考虑，禁止抓取本机或内网地址")
    return url


def fetch_page(url: str, timeout: int = 20, impersonate: str = "chrome",
               stealth: bool = False, allow_local: bool = False):
    """使用 Scrapling 引擎抓取页面，返回 (Response, 实际 URL, 状态码)。"""
    validate_url(url, allow_local)
    timeout = max(3, min(int(timeout or 20), 60))
    kwargs = {"timeout": timeout}
    if stealth:
        from scrapling.fetchers import StealthyFetcher
        page = StealthyFetcher.fetch(url, headless=True, **kwargs)
    else:
        if impersonate and impersonate != "none":
            kwargs["impersonate"] = impersonate
            kwargs["stealthy_headers"] = True
        page = Fetcher.get(url, **kwargs)
    status = int(getattr(page, "status", 200) or 200)
    final_url = str(getattr(page, "url", url) or url)
    if status >= 400:
        raise RuntimeError(f"目标站点返回 HTTP {status}")
    return page, final_url, status


def select_nodes(node, expr: str, kind: str = "css"):
    expr = (expr or "").strip()
    if not expr:
        return None
    if kind == "xpath":
        return node.xpath(expr)
    return node.css(expr)


def match_first(node, expr: str, kind: str = "css"):
    """返回 (匹配类型, 结果对象)。匹配类型: element / text / none。"""
    if not (expr or "").strip():
        return "element", node
    matches = select_nodes(node, expr, kind)
    if matches is None or len(matches) == 0:
        return "none", None
    first = matches[0]
    if isinstance(first, str):
        return "text", first
    if not isinstance(getattr(first, "tag", None), str):
        return "text", first.get_all_text() if hasattr(first, "get_all_text") else str(first)
    # ::attr(...) / ::text 的结果在 Scrapling 中可能以字符串直接返回
    if "::attr(" in expr or "::text" in expr:
        raw = matches.get()
        if isinstance(raw, str) and not raw.lstrip().startswith("<"):
            return "text", raw
    return "element", first


def extract_text_value(node, expr: str = "", kind: str = "css") -> str:
    tag, obj = match_first(node, expr, kind)
    if tag == "none":
        return ""
    if tag == "text":
        return clean_text(obj)
    if hasattr(obj, "get_all_text"):
        return clean_text(obj.get_all_text())
    return clean_text(str(obj))


def extract_html_value(node, expr: str = "", kind: str = "css") -> str:
    tag, obj = match_first(node, expr, kind)
    if tag == "none":
        return ""
    if tag == "text":
        return clean_text(obj)
    return str(getattr(obj, "html_content", "") or "")


def extract_attr_value(node, expr: str, attr: str = "href", kind: str = "css") -> str:
    if "::attr(" in expr or "::text" in expr:
        return extract_text_value(node, expr, kind)
    tag, obj = match_first(node, expr, kind)
    if tag == "none":
        return ""
    if tag == "text":
        return clean_text(obj)
    return clean_text(obj.attrib.get(attr, "")) if hasattr(obj, "attrib") else ""


def extract_markdown_value(node, expr: str = "", kind: str = "css") -> str:
    tag, obj = match_first(node, expr, kind)
    if tag == "none":
        return ""
    if tag == "text":
        return clean_text(obj)
    if hasattr(obj, "markdown"):
        try:
            return clean_text(obj.markdown())
        except Exception:
            pass
    from markdownify import markdownify
    return clean_text(markdownify(str(getattr(obj, "html_content", "") or "")))


def field_value(container, field: dict) -> str:
    expr = str(field.get("selector") or "").strip()
    kind = field.get("kind") or "css"
    ftype = field.get("type") or "text"
    if ftype == "html":
        return extract_html_value(container, expr, kind)
    if ftype == "markdown":
        return extract_markdown_value(container, expr, kind)
    if ftype == "attr":
        return extract_attr_value(container, expr, str(field.get("attr") or "href"), kind)
    return extract_text_value(container, expr, kind)


def collect_fields(container, fields: list) -> dict:
    row = {}
    for field in fields:
        name = str(field.get("name") or "").strip() or "field"
        row[name] = field_value(container, field)
    return row


def strip_noise(html_text: str) -> str:
    try:
        root = lxml_html.fromstring(html_text)
    except Exception:
        return html_text
    for el in list(root.iter()):
        if not hasattr(el, "tag") or not isinstance(el.tag, str):
            continue
        tag = el.tag.lower()
        if tag in NOISE_TAGS:
            el.drop_tree()
            continue
        attr_blob = " ".join(str(el.get(k) or "") for k in ("class", "id", "role", "aria-label"))
        if NOISE_PATTERN.search(attr_blob):
            # 不误删 body / html / 正文容器
            if tag not in ("body", "html", "article", "main"):
                el.drop_tree()
    return lxml_html.tostring(root, encoding="unicode")


def page_title(page, fallback: str = "") -> str:
    try:
        matches = page.css("title::text")
        if matches is not None and len(matches) > 0:
            return clean_text(matches.get())
    except Exception:
        pass
    return fallback


def absolute_url(base: str, href: str) -> str:
    try:
        return urljoin(base, href.strip())
    except Exception:
        return ""


def mode_general(page, params: dict) -> dict:
    expr = str(params.get("selector") or "").strip()
    kind = params.get("selector_type") or "css"
    extract = params.get("extract") or "text"
    max_items = max(1, min(int(params.get("max_items") or 50), 500))

    if not expr:
        if extract == "html":
            content = str(getattr(page, "html_content", "") or "")
        elif extract == "markdown":
            content = extract_markdown_value(page, "")
        elif extract == "links":
            links = []
            for a in (page.css("a") or [])[:max_items]:
                href = absolute_url(str(page.url), str(a.attrib.get("href", "")))
                text = extract_text_value(a)
                if href:
                    links.append({"index": len(links) + 1, "text": text, "href": href})
            return {"items": links, "columns": ["index", "text", "href"]}
        else:
            content = clean_text(page.get_all_text())
        return {"content": content, "items": [], "columns": []}

    matches = select_nodes(page, expr, kind) or []
    items = []
    for idx, _ in enumerate(matches):
        if idx >= max_items:
            break
        if extract == "html":
            items.append({"index": idx + 1, "value": extract_html_value(matches[idx])})
        elif extract == "markdown":
            items.append({"index": idx + 1, "value": extract_markdown_value(matches[idx])})
        elif extract == "links":
            anchors = matches[idx].css("a") if hasattr(matches[idx], "css") else []
            if not anchors and getattr(matches[idx], "tag", "") == "a":
                anchors = [matches[idx]]
            for a in anchors:
                href = absolute_url(str(page.url), str(a.attrib.get("href", "")))
                if href:
                    items.append({"index": len(items) + 1, "text": extract_text_value(a), "href": href})
        else:
            items.append({"index": idx + 1, "value": extract_text_value(matches[idx])})
        if extract == "links" and len(items) >= max_items:
            break
    columns = ["index", "text", "href"] if extract == "links" else ["index", "value"]
    return {"items": items[:max_items], "columns": columns}


def mode_markdown(page, params: dict) -> dict:
    expr = str(params.get("selector") or "").strip()
    kind = params.get("selector_type") or "css"
    cleaned_html = strip_noise(str(getattr(page, "html_content", "") or ""))
    root = Selector(cleaned_html, url=str(page.url))

    if expr:
        tag, obj = match_first(root, expr, kind)
        if tag == "none":
            raise ValueError(f"未找到正文选择器：{expr}")
        target = obj if tag == "element" else root
    else:
        best, best_len = None, 0
        for cand in AUTO_CONTENT_SELECTORS:
            try:
                matches = root.css(cand)
            except Exception:
                continue
            if matches is not None and len(matches) > 0:
                length = len(clean_text(matches[0].get_all_text()))
                if length > best_len:
                    best, best_len = matches[0], length
        target = best if best_len >= 150 else root

    md = extract_markdown_value(target, "")
    if not md:
        md = clean_text(target.get_all_text()) if hasattr(target, "get_all_text") else ""
    title = page_title(page)
    if title and md and not md.startswith("#"):
        md = f"# {title}\n\n{md}"
    char_count = len(re.sub(r"\s+", "", md))
    return {
        "markdown": md,
        "content": md,
        "items": [],
        "columns": [],
        "stats": {"characters": char_count, "lines": len(md.splitlines())},
    }


def parse_html_tables(page, max_items: int) -> list:
    tables = page.css("table") or []
    rows = []
    for table in tables[:5]:
        header_cells = table.css("thead th") or []
        if not header_cells:
            first_row = table.css("tr")
            header_cells = first_row[0].css("th, td") if first_row else []
            body_rows = list(first_row)[1:] if first_row else []
        else:
            body_rows = table.css("tbody tr") or table.css("tr") or []
        headers = [extract_text_value(c) or f"列{i + 1}" for i, c in enumerate(header_cells)]
        if not headers:
            continue
        for tr in body_rows:
            if len(rows) >= max_items:
                return rows
            cells = tr.css("th, td") or []
            row = {headers[i] if i < len(headers) else f"列{i + 1}": extract_text_value(c)
                   for i, c in enumerate(cells)}
            if any(row.values()):
                rows.append(row)
    return rows


def mode_table(page, params: dict) -> dict:
    expr = str(params.get("selector") or "").strip()
    kind = params.get("selector_type") or "css"
    fields = params.get("fields") or []
    auto_table = bool(params.get("auto_table", False))
    max_items = max(1, min(int(params.get("max_items") or 100), 500))

    rows = []
    if auto_table or not expr:
        rows = parse_html_tables(page, max_items)

    if not rows and expr:
        containers = select_nodes(page, expr, kind) or []
        if fields:
            for c in containers[:max_items]:
                rows.append(collect_fields(c, fields))
        else:
            for i, c in enumerate(containers[:max_items]):
                rows.append({"index": i + 1, "value": extract_text_value(c)})
    elif rows and fields and expr:
        # 同时给了容器选择器和字段映射时，优先使用字段映射
        containers = select_nodes(page, expr, kind) or []
        if containers:
            rows = [collect_fields(c, fields) for c in containers[:max_items]]

    columns = []
    for row in rows:
        for key in row.keys():
            if key not in columns:
                columns.append(key)
    return {"items": rows, "columns": columns}


def mode_framework(page, params: dict, allow_local: bool = False,
                   timeout: int = 20, impersonate: str = "chrome",
                   stealth: bool = False) -> dict:
    container_expr = str(params.get("selector") or "").strip()
    kind = params.get("selector_type") or "css"
    fields = params.get("fields") or []
    next_expr = str(params.get("next_selector") or "").strip()
    max_pages = max(1, min(int(params.get("max_pages") or 1), 20))
    max_items = max(1, min(int(params.get("max_items") or 200), 500))
    delay = max(0.0, min(float(params.get("delay") or 0.2), 5.0))

    current = page
    current_url = str(getattr(page, "url", params.get("url")))
    visited = set()
    rows = []
    pages_crawled = 0

    while pages_crawled < max_pages and len(rows) < max_items:
        norm = current_url.split("#")[0]
        if norm in visited:
            break
        visited.add(norm)
        pages_crawled += 1

        containers = (select_nodes(current, container_expr, kind) or []) if container_expr else [current]
        for c in containers:
            if len(rows) >= max_items:
                break
            rows.append(collect_fields(c, fields) if fields else
                        {"index": len(rows) + 1, "value": extract_text_value(c)})

        if not next_expr or pages_crawled >= max_pages or len(rows) >= max_items:
            break
        tag, obj = match_first(current, next_expr, kind)
        if tag == "none":
            break
        href = (extract_attr_value(current, next_expr, "href", kind)
                if tag == "element" else extract_text_value(current, next_expr, kind))
        if not href or href.startswith("javascript:"):
            break
        next_url = absolute_url(current_url, href)
        if not next_url or next_url.split("#")[0] in visited:
            break
        if delay:
            time.sleep(delay)
        current, current_url, _ = fetch_page(
            next_url, timeout=timeout, impersonate=impersonate,
            stealth=stealth, allow_local=allow_local,
        )

    columns = []
    for row in rows:
        for key in row.keys():
            if key not in columns:
                columns.append(key)
    return {"items": rows, "columns": columns, "stats": {"pages": pages_crawled}}


def handle_scrape(payload: dict, allow_local: bool = False) -> dict:
    mode = payload.get("mode") or "general"
    if mode not in ("general", "markdown", "table", "framework"):
        raise ValueError("未知的抓取模式：" + str(mode))
    url = validate_url(payload.get("url"), allow_local)
    timeout = max(3, min(int(payload.get("timeout") or 20), 60))
    impersonate = str(payload.get("impersonate") or "chrome")
    stealth = bool(payload.get("stealth", False))
    started = time.perf_counter()

    page, final_url, status = fetch_page(
        url, timeout=timeout, impersonate=impersonate,
        stealth=stealth, allow_local=allow_local,
    )
    title = page_title(page, final_url)

    if mode == "general":
        result = mode_general(page, payload)
    elif mode == "markdown":
        result = mode_markdown(page, payload)
    elif mode == "table":
        result = mode_table(page, payload)
    else:
        result = mode_framework(
            page, payload, allow_local=allow_local, timeout=timeout,
            impersonate=impersonate, stealth=stealth,
        )

    result.update({
        "ok": True,
        "mode": mode,
        "url": url,
        "final_url": final_url,
        "title": title,
        "status": status,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    })
    result.setdefault("content", "")
    result.setdefault("markdown", "")
    warnings = []
    if not result.get("items") and not result.get("content") and not result.get("markdown"):
        selector = str(payload.get("selector") or "").strip()
        if selector:
            warnings.append(
                f"选择器「{selector}」未匹配到元素；已附上整页文本预览，可调整选择器或留空抓取整页。"
            )
        elif mode in ("table", "framework"):
            warnings.append("未提取到结构化数据；可尝试更换容器选择器或字段映射。")
        else:
            warnings.append("未提取到内容，可能页面依赖 JavaScript 渲染，可尝试勾选「隐身浏览器模式」。")
        result["preview"] = clean_text(page.get_all_text())[:4000]
    result["warnings"] = warnings
    stats = result.setdefault("stats", {})
    stats.setdefault("items", len(result.get("items") or []))
    stats.setdefault("pages", 1)
    return result


class Handler(BaseHTTPRequestHandler):
    server_version = "ScraplingMini/1.0"
    allow_local = False

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def _send_json(self, data: dict, code: int = 200):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            body = (BASE_DIR / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/health":
            self._send_json({"ok": True, "engine": "scrapling", "allow_local": self.allow_local})
        else:
            self._send_json({"ok": False, "error": "页面不存在"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        if path != "/api/scrape":
            self._send_json({"ok": False, "error": "接口不存在"}, 404)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                raise ValueError("请求体过大")
            raw = self.rfile.read(length)
            payload = json.loads(raw.decode("utf-8"))
            result = handle_scrape(payload, allow_local=self.allow_local)
            self._send_json(result)
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            sys.stderr.write("抓取失败: %r\n" % exc)
            self._send_json({"ok": False, "error": f"抓取失败：{type(exc).__name__}: {exc}"}, 500)


def main():
    parser = argparse.ArgumentParser(description="Scrapling Mini 本地网页抓取小工具")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    parser.add_argument("--allow-local", action="store_true", help="允许抓取本机/内网地址（仅本地调试用）")
    args = parser.parse_args()
    Handler.allow_local = args.allow_local
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"Scrapling Mini 已启动：http://127.0.0.1:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
