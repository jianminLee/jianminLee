"""拉取博客 RSS/Atom 源并幂等更新 README.md 最新文章列表。"""

from __future__ import annotations

import datetime
import email.utils
import html
import pathlib
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

FEED_URL = "https://www.orzlee.com/feed"
MAX_POSTS = 5
REQUEST_TIMEOUT = 15
# 统一转换为东八区日期，避免 UTC 跨日导致文章日期与博客展示不一致
UTC_PLUS_8 = datetime.timezone(datetime.timedelta(hours=8))
USER_AGENT = "OrzLee-Profile-Updater/1.0 (+https://github.com/jianminLee)"

ROOT = pathlib.Path(__file__).resolve().parent
README_PATH = ROOT / "README.md"
BLOG_MARKER = "blog"


def _local_name(tag: str) -> str:
    """剥离 XML 命名空间前缀，便于兼容 RSS 2.0 与 Atom。"""
    return tag.rsplit("}", 1)[-1]


def _child_text(element: ET.Element, *names: str) -> str:
    """按候选标签名顺序读取首个非空直接子元素文本。"""
    for name in names:
        for child in element:
            if _local_name(child.tag) == name and child.text:
                text = child.text.strip()
                if text:
                    return text
    return ""


def _extract_url(element: ET.Element) -> str:
    """提取文章链接并去除 `#` 锚点片段，兼容 RSS `<link>` 文本与 Atom `href` 属性。"""
    fallback_url = ""
    for child in element:
        if _local_name(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or "").strip()
        if href:
            rel = (child.attrib.get("rel") or "").strip().lower()
            if rel in ("", "alternate"):
                return href.split("#", 1)[0].strip()
            if not fallback_url:
                fallback_url = href
            continue
        if child.text and child.text.strip():
            return child.text.strip().split("#", 1)[0].strip()
    return fallback_url.split("#", 1)[0].strip()


def format_publish_date(raw_date: str) -> str:
    """将 RFC 2822（RSS）或 ISO 8601（Atom）发布时间转为 UTC+8 的 YYYY-MM-DD。"""
    text = raw_date.strip()
    if not text:
        raise ValueError("文章缺少发布日期字段")

    parsed: datetime.datetime | None = None
    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        parsed = None

    if parsed is None:
        iso_candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            parsed = datetime.datetime.fromisoformat(iso_candidate)
        except ValueError as exc:
            raise ValueError(f"无法解析发布日期: {raw_date!r}") from exc

    # 无时区信息的日期按 UTC 解释，再统一转东八区
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)

    return parsed.astimezone(UTC_PLUS_8).strftime("%Y-%m-%d")


def fetch_feed_xml(url: str = FEED_URL) -> bytes:
    """通过标准库拉取 Feed 原始字节；HTTP 或网络异常直接抛出以阻止覆盖 README。"""
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.1",
        },
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        status = getattr(response, "status", 200)
        if status >= 400:
            raise RuntimeError(f"拉取 Feed 失败，HTTP 状态码: {status}")
        payload = response.read()

    if not payload:
        raise RuntimeError("拉取 Feed 返回空响应")
    return payload


def parse_blog_entries(xml_bytes: bytes, limit: int = MAX_POSTS) -> list[dict[str, str]]:
    """解析 RSS 2.0 或 Atom 条目，返回最新 `limit` 篇文章。"""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise RuntimeError(f"Feed XML 解析失败: {exc}") from exc

    # RSS 2.0 使用 <item>，Atom 使用 <entry>
    nodes = [elem for elem in root.iter() if _local_name(elem.tag) == "item"]
    if not nodes:
        nodes = [elem for elem in root.iter() if _local_name(elem.tag) == "entry"]

    entries: list[dict[str, str]] = []
    for node in nodes:
        title = _child_text(node, "title")
        url = _extract_url(node)
        raw_date = _child_text(node, "pubDate", "published", "updated", "date")
        if not (title and url and raw_date):
            continue
        entries.append(
            {
                "title": title,
                "url": url,
                "published": format_publish_date(raw_date),
            }
        )
        if len(entries) >= limit:
            break

    # 防止源结构变更或临时故障导致清空 README 文章列表
    if not entries:
        raise RuntimeError("未从 Feed 解析出任何有效文章条目，已放弃更新 README.md")

    return entries


def escape_markdown_text(text: str) -> str:
    """规范化空白并转义 GFM 表格与链接中的特殊字符，防止标题破坏表格结构。"""
    normalized = re.sub(r"\s+", " ", html.unescape(text)).strip()
    for char in ("\\", "|", "[", "]"):
        normalized = normalized.replace(char, f"\\{char}")
    return normalized


def escape_markdown_url(url: str) -> str:
    """转义链接中的空白与括号，避免破坏 Markdown 链接语法。"""
    return url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def render_blog_table(entries: list[dict[str, str]]) -> str:
    """将文章列表渲染为移动端友好的 GFM Markdown 表格。"""
    lines = [
        "| Date | Article |",
        "| :--- | :--- |",
    ]
    for entry in entries:
        title = escape_markdown_text(entry["title"])
        url = escape_markdown_url(entry["url"])
        lines.append(f"| `{entry['published']}` | [{title}]({url}) |")
    return "\n".join(lines)


def replace_chunk(content: str, marker: str, chunk: str, inline: bool = False) -> str:
    """替换成对注释锚点之间的内容；锚点缺失时报错，并用 lambda 避免反斜杠误解析。"""
    pattern = re.compile(
        rf"<!-- {re.escape(marker)} starts -->.*?<!-- {re.escape(marker)} ends -->",
        re.DOTALL,
    )
    if not pattern.search(content):
        raise ValueError(f"README 缺少锚点标记: <!-- {marker} starts --> ... <!-- {marker} ends -->")

    body = chunk if inline else f"\n{chunk}\n"
    replacement = f"<!-- {marker} starts -->{body}<!-- {marker} ends -->"
    # 使用 lambda 返回字面字符串，防止标题里的转义反斜杠触发 re.sub 反向引用错误
    return pattern.sub(lambda _: replacement, content, count=1)


def main() -> int:
    try:
        xml_bytes = fetch_feed_xml(FEED_URL)
        entries = parse_blog_entries(xml_bytes, limit=MAX_POSTS)
        table_md = render_blog_table(entries)

        original = README_PATH.read_text(encoding="utf-8")
        rewritten = replace_chunk(original, BLOG_MARKER, table_md)

        # 内容无变化时不重复写入，保证重复运行的幂等性
        if rewritten != original:
            README_PATH.write_text(rewritten, encoding="utf-8")
    except (urllib.error.URLError, ET.ParseError, OSError, ValueError, RuntimeError) as exc:
        print(f"Error updating README.md: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
