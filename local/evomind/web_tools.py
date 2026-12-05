import ipaddress
import json
import os
import re
from html import unescape
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from jsonschema import Draft202012Validator

from evomind.card_design import FIELDS as DESIGN_FIELDS, design_card


def _object(**properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _text(limit):
    return {"type": "string", "maxLength": limit}


URL = _text(2048)
GITHUB_LOGIN = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?"
GITHUB_PROFILE = re.compile(rf"https?://(?:www\.)?github\.com/({GITHUB_LOGIN})(?:/)?(?=$|[\s)>\],;#?]|\.(?:\s|$))", re.I)
SEARCH_UNAVAILABLE = "Поиск недоступен в этой среде. Укажи прямую ссылку или точный GitHub-ник."
LINK = {"url": URL, "title": _text(200), "description": _text(500)}
MAX_WEB_FETCHES = 4
MAX_SEARCH_RESULTS = 6
PAGE = _object(type={"const": "web_page"}, **LINK, text=_text(4000))
STYLE = {
    "layout": {"enum": ["compact", "wide"]},
    "accent": {"enum": ["blue", "green", "red", "purple", "neutral"]},
    "show_description": {"type": "boolean"},
    "show_excerpt": {"type": "boolean"},
}
RESULTS = _object(type={"const": "web_search"}, query=_text(300),
                  results={"type": "array", "maxItems": MAX_SEARCH_RESULTS, "items": _object(**LINK)})
PREVIEW = _object(type={"const": "site_preview"}, **LINK, excerpt=_text(360), **STYLE)
DESIGN = _object(type={"const": "html_card"}, url=URL, title=_text(200), **DESIGN_FIELDS)


def _card(name, description, input_schema, output_schema):
    return {"tool_id": name, "version": 1, "name": name, "description": description,
            "input_schema": input_schema, "output_schema": output_schema, "kind": "builtin_web"}


CARDS = {
    "web_search": _card("web_search", "Поиск публичных страниц. Возвращает results с URL, заголовками и описаниями.",
                        _object(query={"type": "string", "minLength": 1, "maxLength": 300}), RESULTS),
    "read_page": _card("read_page", "Читает публичную страницу по уже известному URL. Возвращает объект web_page.",
                       _object(url=URL), PAGE),
    "github_profile": _card("github_profile", "Получает публичный профиль GitHub по точному нику. "
                            "Используй для чтения профиля. Аргумент username — ник без @, без URL и названия репозитория.",
                            _object(username={"type": "string", "pattern": rf"^{GITHUB_LOGIN}$"}), PAGE),
    "site_preview": _card("site_preview", "Показывает карточку страницы из read_page. Укажи компоновку, цвет и поля.",
                          _object(page=PAGE, **STYLE), PREVIEW),
    "design_card": _card("design_card", "Qwen оформляет страницу из read_page собственным HTML и CSS по описанию brief.",
                         _object(page=PAGE, brief={"type": "string", "minLength": 1, "maxLength": 600}), DESIGN),
}


def public_url(value):
    if not isinstance(value, str) or len(value) > 2048 or re.search(r"[\s\\\x00-\x1f\x7f]", value):
        raise ValueError("Нужен URL публичной страницы.")
    parsed = urlsplit(value)
    if (parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username is not None
            or parsed.port not in (None, 80 if parsed.scheme == "http" else 443)):
        raise ValueError("Разрешены публичные HTTP и HTTPS ссылки без учётных данных.")
    host = parsed.hostname.rstrip(".")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        ascii_host = host.encode("idna").decode("ascii")
        labels = ascii_host.split(".")
        if (len(labels) < 2 or not labels[-1].isalpha() and not labels[-1].startswith("xn--")
                or labels[-1] in ("local", "localhost", "internal", "test", "invalid", "onion")
                or any(not re.fullmatch(r"[a-z\d](?:[a-z\d-]{0,61}[a-z\d])?", part) for part in labels)):
            raise ValueError("Нужен публичный домен.") from None
    else:
        if not address.is_global or address.is_multicast:
            raise ValueError("Этот адрес находится вне публичного интернета.")
    return parsed._replace(fragment="").geturl()


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _json_request(request, provider):
    try:
        with build_opener(_NoRedirect).open(request, timeout=8) as response:
            data = response.read(512_001)
        if len(data) > 512_000:
            raise ValueError(f"Ответ {provider} слишком большой.")
        payload = json.loads(data)
        if isinstance(payload, dict):
            return payload
    except HTTPError as error:
        raise ValueError(f"{provider} вернул HTTP {error.code}.") from None
    except (TimeoutError, URLError, OSError) as error:
        reason = error.reason if isinstance(error, URLError) else error
        message = "не ответил вовремя" if isinstance(reason, TimeoutError) else "недоступен по сети"
        raise ValueError(f"{provider} {message}.") from None
    except (UnicodeError, json.JSONDecodeError):
        raise ValueError(f"{provider} вернул ответ, который не удалось прочитать как JSON.") from None
    raise ValueError(f"{provider} вернул неожиданный формат данных.")


def _clean(text, limit):
    return " ".join(unescape(text).split())[:limit] if isinstance(text, str) else ""


class WebTools:
    cards = CARDS

    def __init__(self):
        self.search_key = os.getenv("TAVILY_API_KEY")
        self.reader_key = os.getenv("JINA_API_KEY")
        self.remaining = MAX_WEB_FETCHES
        self.cache = {}

    def unavailable_reason(self, name):
        if name == "web_search" and not self.search_key:
            return SEARCH_UNAVAILABLE
        return None

    def run(self, name, arguments, *, generate=None):
        card = self.cards[name]
        Draft202012Validator(card["input_schema"]).validate(arguments)
        reason = self.unavailable_reason(name)
        if reason:
            raise ValueError(reason)
        if name in ("site_preview", "design_card"):
            page = arguments["page"]
            if not any(action in ("read_page", "github_profile") and opened == page
                       for (action, _), opened in self.cache.items()):
                raise ValueError("Для предпросмотра передай результат read_page или github_profile из этой цепочки.")
            if name == "design_card":
                result = {"type": "html_card", "url": public_url(page["url"]), "title": page["title"],
                          **design_card(generate, page, arguments["brief"])}
                Draft202012Validator(card["output_schema"]).validate(result)
                return result
            preview = {"type": "site_preview", **{field: page[field] for field in LINK},
                       "excerpt": _excerpt(page["text"]), **{field: arguments[field] for field in STYLE}}
            public_url(preview["url"])
            return preview
        if name == "web_search":
            return self._fetch(name, arguments["query"].strip(), self._search)
        if name == "github_profile":
            return self._fetch(name, arguments["username"].lower(), self._github_profile)
        return self._fetch(name, public_url(arguments["url"]), self._read)

    def _fetch(self, name, value, fetch):
        key = (name, value)
        if key not in self.cache:
            if self.remaining == 0:
                raise ValueError("Достигнут лимит веб-обращений для одного сообщения.")
            self.remaining -= 1
            result = fetch(value)
            Draft202012Validator(self.cards[name]["output_schema"]).validate(result)
            self.cache[key] = result
        return self.cache[key]

    def _search(self, query):
        if not query:
            raise ValueError("Укажи поисковый запрос.")
        body = json.dumps({"query": query, "search_depth": "basic", "max_results": MAX_SEARCH_RESULTS}).encode()
        request = Request("https://api.tavily.com/search", data=body, headers={
            "Authorization": f"Bearer {self.search_key}", "Content-Type": "application/json",
        })
        payload = _json_request(request, "Tavily")
        matches = payload.get("results")
        if not isinstance(matches, list):
            raise ValueError("Tavily не вернул список результатов.")
        results = []
        seen = set()
        for item in matches[:MAX_SEARCH_RESULTS]:
            if not isinstance(item, dict):
                continue
            try:
                url = public_url(item.get("url"))
            except ValueError:
                continue
            if url not in seen:
                results.append({"url": url, "title": _clean(item.get("title"), 200) or urlsplit(url).hostname[:200],
                                "description": _clean(item.get("content"), 500)})
                seen.add(url)
        return {"type": "web_search", "query": query, "results": results}

    def _github_profile(self, username):
        request = Request(f"https://api.github.com/users/{username}", headers={
            "Accept": "application/vnd.github+json", "User-Agent": "EvoMind",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        data = _json_request(request, "GitHub API")
        login = data.get("login")
        if not isinstance(login, str) or not re.fullmatch(GITHUB_LOGIN, login):
            raise ValueError("GitHub API вернул профиль без корректного ника.")
        title = _clean(data.get("name"), 150)
        fields = [f"GitHub: @{login}"]
        for key, label in (("company", "Организация"), ("location", "Местоположение"),
                           ("public_repos", "Публичные репозитории"), ("followers", "Подписчики")):
            value = data.get(key)
            if type(value) is int or (isinstance(value, str) and value.strip()):
                fields.append(f"{label}: {str(value).strip()[:200]}")
        return {"type": "web_page", "url": f"https://github.com/{login}",
                "title": f"{title} (@{login})" if title else f"@{login}",
                "description": _clean(data.get("bio"), 500), "text": "\n".join(fields)}

    def _read(self, url):
        headers = {"Accept": "application/json", "X-Timeout": "6", "X-Remove-Selector": "nav, header, footer, noscript"}
        if self.reader_key:
            headers["Authorization"] = f"Bearer {self.reader_key}"
        target = quote(url, safe=":/%?&=+;,-._~@!$()*[]")
        request = Request(f"https://r.jina.ai/{target}", headers=headers)
        data = _json_request(request, "Jina Reader").get("data")
        if not isinstance(data, dict) or not _clean(data.get("content"), 1):
            raise ValueError("На странице не удалось получить текст.")
        if isinstance(data.get("httpStatus"), int) and not 200 <= data["httpStatus"] < 300:
            raise ValueError("Публичная страница вернула ошибку.")
        resolved = public_url(data.get("finalUrl") or data.get("url") or url)
        return {"type": "web_page", "url": resolved,
                "title": _clean(data.get("title"), 200) or urlsplit(resolved).hostname[:200],
                "description": _clean(data.get("description"), 500), "text": _clean(data["content"], 4000)}


def _excerpt(text):
    text = re.sub(r"!?\[([^]]*)\]\(https?://[^)]+\)", r"\1", text)
    text = re.sub(r"(^|\s)#{1,6}\s+", r"\1", text).replace("**", "")
    return text if len(text) <= 360 else text[:359].rsplit(" ", 1)[0] + "…"
