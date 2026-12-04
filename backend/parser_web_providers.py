import json
import re
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


PROVIDERS = {
    "commoncrawl": ("Common Crawl", 30, "month", "https://www.commoncrawl.org/terms-of-use"),
    "tavily": ("Tavily", 1000, "month", "https://help.tavily.com/articles/1612400809-storing-caching-retaining-output"),
    "serper": ("Serper", 2500, "total", "https://serper.dev/terms"),
    "exa": ("Exa", 2500, "month", "https://exa.ai/pricing"),
    "wikimedia": ("Wikimedia", 100, "month", "https://foundation.wikimedia.org/wiki/Policy:Terms_of_Use"),
    "telediscover": ("Telediscover", 120, "month", "https://telediscover.com/docs/api"),
}
KEYLESS = {"commoncrawl", "wikimedia", "telediscover"}
UNAVAILABLE = {
    "Bing": "Попередній Bing Search API припинено.",
    "Google": "Custom Search JSON API закрито для нових клієнтів.",
    "Яндекс": "Пошукові запити Cloud Search API тарифікуються.",
    "Brave Search": "Для тривалого збереження результатів потрібні окремі права.",
}
USERNAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{4,31}\Z")
RESERVED = {"share", "joinchat", "login", "proxy", "addstickers", "addemoji", "addtheme", "socks", "boost",
            "contact", "setlanguage", "invoice", "addlist", "confirmphone", "bg", "giftcode", "addstickers"}
HOSTS = {"index.commoncrawl.org", "api.tavily.com", "google.serper.dev", "api.exa.ai",
         "en.wikipedia.org", "uk.wikipedia.org", "ru.wikipedia.org", "telediscover.com"}


class QuotaError(ValueError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def read(url, headers=None, body=None, *, lines=False):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in HOSTS:
        raise ValueError("Невідомий пошуковий API")
    request = Request(url, headers={"User-Agent": "GramGPT Parser V3", "Accept": "application/json",
                                    "Content-Type": "application/json", **(headers or {})},
                      data=json.dumps(body).encode() if body is not None else None)
    with build_opener(NoRedirect()).open(request, timeout=15) as response:
        if lines:
            rows = []
            for _ in range(100):
                line = response.readline(65537)
                if not line:
                    break
                if len(line) > 65536:
                    raise ValueError("Запис індексу завеликий")
                rows.append(json.loads(line))
            return rows
        result = response.read(2 * 1024 * 1024 + 1)
        if len(result) > 2 * 1024 * 1024:
            raise ValueError("Відповідь пошукового API завелика")
        return json.loads(result)


def username(url, *, allow_bot=False):
    try:
        parts = urlsplit(url)
    except (TypeError, ValueError):
        return None
    if parts.scheme not in {"http", "https"} or parts.netloc.lower() not in {"t.me", "telegram.me", "www.t.me"}:
        return None
    path = parts.path.strip("/").split("/")
    if path[0] == "s":
        path = path[1:]
    if not path or len(path) > 2 or len(path) == 2 and not (path[1].isascii() and path[1].isdigit()):
        return None
    name = path[0].lower()
    return name if USERNAME.fullmatch(name) and name not in RESERVED and (allow_bot or not name.endswith("bot")) else None


def tavily_available(key, get=read, *, allow_null_paygo=False):
    result = get("https://api.tavily.com/usage", {"Authorization": "Bearer " + key})
    account = result["account"]
    paygo_limit = account.get("paygo_limit")
    paygo_disabled = (type(paygo_limit) in (int, float) and paygo_limit == 0
                      or allow_null_paygo and "paygo_limit" in account and paygo_limit is None)
    if (str(account.get("current_plan", "")).casefold() not in {"researcher", "free"}
            or not paygo_disabled
            or account.get("paygo_usage", -1) != 0
            or account.get("plan_limit") != 1000):
        raise QuotaError("Безкоштовний план Tavily без оплати понад ліміт не підтверджено")
    remaining = 1000 - int(account["plan_usage"])
    key_data = result.get("key", {})
    if key_data.get("limit") is not None:
        remaining = min(remaining, int(key_data["limit"]) - int(key_data["usage"]))
    if remaining <= 0:
        raise QuotaError("Безкоштовну квоту Tavily вичерпано")
    return remaining


def serper_available(key, get=read):
    payload = get("https://google.serper.dev/account", {"X-API-KEY": key})
    balance = payload.get("balance")
    if type(balance) is not int or not 0 < balance <= PROVIDERS["serper"][1]:
        raise QuotaError("Безкоштовний залишок Serper недоступний")
    return balance


def query_urls(provider, query, key="", get=read, *, metadata=False):
    if provider == "telediscover":
        term = query.removeprefix("site:t.me ").strip()
        if not term or "/" in term or len(term) > 80:
            return []
        try:
            listings = get("https://telediscover.com/api/v1/search/" + quote(term, safe=""))
        except HTTPError as error:
            if error.code == 404:
                return []
            raise
        if not isinstance(listings, list):
            raise ValueError("Некоректний формат каталогу Telediscover")
        return [
            {"url": "https://t.me/" + item["username"], "title": item.get("name"),
             "description": item.get("short_description"), "kind": item["type"],
             "language": directory_language(item.get("language")), "members": item.get("total_members")}
            if metadata else "https://t.me/" + item["username"]
            for item in listings[:8] if isinstance(item, dict) and item.get("type") in {"channel", "supergroup"}
            and isinstance(item.get("username"), str) and USERNAME.fullmatch(item["username"])
        ]
    def results(rows, url_key, snippet_key):
        return [{"url": row[url_key], "title": row.get("title"), "description": row.get(snippet_key)}
                if metadata else row[url_key] for row in rows if row.get(url_key)]

    if provider == "commoncrawl":
        # Exact URL lookup keeps the query small and avoids scanning the entire t.me hostname.
        archive, _, name = query.partition(" ")
        if not re.fullmatch(r"CC-MAIN-\d{4}-\d{2}", archive) or not USERNAME.fullmatch(name):
            raise ValueError("Некоректний випуск Common Crawl")
        params = urlencode({"url": "t.me/" + name, "output": "json", "filter": "status:200"})
        try:
            rows = get(f"https://index.commoncrawl.org/{archive}-index?{params}", lines=True)
        except HTTPError as error:
            if error.code == 404:
                return []
            raise
        return [item["url"] for item in rows if item.get("url")]
    if provider == "wikimedia":
        term = query.removeprefix("site:t.me ")
        lang = "uk" if re.search("[іїєґ]", term, re.I) else "ru" if re.search("[а-я]", term, re.I) else "en"
        params = urlencode({"action": "query", "generator": "search", "gsrsearch": term + ' insource:"t.me"',
                            "gsrlimit": 5, "gsrnamespace": 0, "prop": "extlinks", "elquery": "t.me",
                            "ellimit": 20, "format": "json", "formatversion": 2})
        result = get(f"https://{lang}.wikipedia.org/w/api.php?{params}")
        return [link["url"] for page in result.get("query", {}).get("pages", [])
                for link in page.get("extlinks", []) if link.get("url")]
    if provider == "tavily":
        result = get("https://api.tavily.com/search", {"Authorization": "Bearer " + key}, {
            "query": query, "search_depth": "basic", "auto_parameters": False, "include_domains": ["t.me"],
            "max_results": 10, "include_answer": False, "include_raw_content": False, "include_images": False,
        })
        return results(result["results"], "url", "content")
    if provider == "serper":
        result = get("https://google.serper.dev/search", {"X-API-KEY": key}, {"q": query, "num": 10})
        return results(result.get("organic", []), "link", "snippet")
    if provider == "exa":
        result = get("https://api.exa.ai/search", {"x-api-key": key}, {
            "query": query.removeprefix("site:t.me "), "type": "lite", "numResults": 10, "includeDomains": ["t.me"],
        })
        return results(result["results"], "url", "text")
    raise ValueError("Невідома пошукова система")


def query_results(provider, query, key):
    return query_urls(provider, query, key, metadata=True)


def directory_language(value):
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return {"english": "en", "russian": "ru", "ukrainian": "uk", "german": "de", "polish": "pl",
            "french": "fr", "spanish": "es", "portuguese": "pt"}.get(value,
                value if re.fullmatch(r"[a-z]{2,3}", value) else None)


def current_archive(get=read):
    archives = get("https://index.commoncrawl.org/collinfo.json")
    return archives[0]["id"]
