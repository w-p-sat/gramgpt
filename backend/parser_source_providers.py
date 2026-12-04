"""Bounded discovery through public platform APIs."""

import json
import os
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

FORMATS = {".csv", ".json", ".txt", ".xlsx"}
PROVIDERS = ("github", "huggingface", "zenodo", "kaggle", "wikimedia")
TERMS = {
    "github": "https://docs.github.com/en/site-policy/github-terms/github-terms-of-service",
    "huggingface": "https://huggingface.co/terms-of-service",
    "zenodo": "https://about.zenodo.org/terms/",
    "kaggle": "https://www.kaggle.com/terms",
    "wikimedia": "https://foundation.wikimedia.org/wiki/Policy:Terms_of_Use",
    "tgsonar": "https://tgsonar.com/en/ai/",
}
HOSTS = {
    "github.com", "api.github.com", "raw.githubusercontent.com", "huggingface.co", "cdn-lfs.huggingface.co",
    "cas-bridge.xethub.hf.co", "zenodo.org", "www.kaggle.com", "api.kaggle.com", "storage.googleapis.com",
    "en.wikipedia.org", "ru.wikipedia.org", "uk.wikipedia.org", "tgsonar.com",
}
LICENSE_NAMES = {
    "cc0-1.0": "CC0-1.0", "cc-by-4.0": "CC-BY-4.0", "odc-by-1.0": "ODC-BY-1.0",
    "cc by 4.0": "CC-BY-4.0", "cc0: public domain": "CC0-1.0",
}


@dataclass(frozen=True)
class Finding:
    title: str
    page: str
    file: str
    format: str
    declared_license: str = ""
    username: str = ""
    catalog_license: bool = False


def format_of(name):
    return PurePosixPath(name.lower()).suffix


def catalog_file(path, collection):
    if format_of(path) not in FORMATS:
        return False
    tokens = set(re.findall(r"[a-z]+", PurePosixPath(path).stem.casefold()))
    if tokens & {"messages", "users", "members", "reactions", "hashtags", "channels", "language", "readme", "license"}:
        return False
    group_terms = {"group", "groups", "chat", "chats", "communities"}
    context = set(re.findall(r"[a-z]+", collection.casefold()))
    return bool(tokens & group_terms or
                tokens & {"data", "dataset", "catalog", "catalogue", "directory", "list"} and context & group_terms)


def allowed_url(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and parts.netloc.lower() in HOSTS


class PublicRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        if not allowed_url(newurl):
            raise ValueError("Непогоджений домен перенаправлення")
        redirected = super().redirect_request(request, fp, code, msg, headers, newurl)
        if redirected and urlsplit(newurl).netloc != urlsplit(request.full_url).netloc:
            redirected.remove_header("Authorization")
        return redirected


def public_open(url, accept):
    if not allowed_url(url):
        raise ValueError("Домен відсутній у переліку дозволених API")
    headers = {"User-Agent": "GramGPT-Parser/3.0 (https://www.mediawiki.org/wiki/API:Etiquette)", "Accept": accept}
    if urlsplit(url).netloc in {"www.kaggle.com", "api.kaggle.com"} and os.getenv("KAGGLE_API_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["KAGGLE_API_TOKEN"]
    return build_opener(PublicRedirects()).open(Request(url, headers=headers), timeout=20)


def get_json(base, **params):
    url = base + ("?" + urlencode(params) if params else "")
    with public_open(url, "application/json") as response:
        if response.headers.get_content_type() == "text/html":
            raise PermissionError("API не повернув відкритий JSON")
        body = response.read(4 * 1024 * 1024 + 1)
        if len(body) > 4 * 1024 * 1024:
            raise ValueError("Відповідь API перевищила ліміт")
    return json.loads(body)


def github(query, cursor, get):
    payload = get("https://api.github.com/search/repositories", q=query, per_page=5, page=int(cursor or 1))
    repositories = payload["items"]
    findings = []
    for repo in repositories:
        name = repo["full_name"]
        branch = quote(repo["default_branch"], safe="")
        tree = get(f"https://api.github.com/repos/{name}/git/trees/{branch}")
        for item in tree["tree"]:
            path = item["path"]
            if item["type"] == "tree" and path.lower() in {"data", "datasets", "export", "exports"}:
                subtree = get(f"https://api.github.com/repos/{name}/git/trees/{item['sha']}")
                for child in subtree["tree"]:
                    child_path = path + "/" + child["path"]
                    if child["type"] == "blob" and catalog_file(child_path, name):
                        findings.append(Finding(child_path, repo["html_url"], f"https://raw.githubusercontent.com/{name}/{branch}/{quote(child_path)}", format_of(child_path)))
            if item["type"] == "blob" and catalog_file(path, name):
                findings.append(Finding(path, repo["html_url"], f"https://raw.githubusercontent.com/{name}/{branch}/{quote(path)}", format_of(path)))
    return findings, str(int(cursor or 1) + 1) if len(repositories) == 5 and int(cursor or 1) < 20 else ""


def huggingface(query, cursor, get):
    results = get("https://huggingface.co/api/datasets", search=query, limit=10, full="true")
    if not results and "telegram" in query.casefold() and query.casefold() != "telegram":
        results = get("https://huggingface.co/api/datasets", search="telegram", limit=10, full="true")
    findings = []
    for dataset in results:
        if dataset.get("gated") or dataset.get("private"):
            continue
        name = dataset["id"]
        tags = dataset.get("tags", [])
        license = next((tag.split(":", 1)[1] for tag in tags if tag.startswith("license:")), "")
        for file in dataset.get("siblings", []):
            path = file["rfilename"]
            if catalog_file(path, name):
                page = f"https://huggingface.co/datasets/{name}"
                findings.append(Finding(path, page, f"{page}/resolve/main/{quote(path)}", format_of(path), license))
    return findings, ""


def zenodo_files(record):
    metadata = record["metadata"]
    license = (metadata.get("license") or {}).get("id", "")
    catalog_license = (
        metadata.get("access_right") == "open"
        and metadata.get("resource_type", {}).get("type") == "dataset"
        and bool(re.search(r"(?:catalog(?:ue)?|directory|list).{0,35}public telegram groups",
                           metadata.get("title", ""), re.I))
    )
    for item in record.get("files", []):
        suffix = format_of(item["key"])
        url = item.get("links", {}).get("self")
        if catalog_file(item["key"], metadata["title"]) and url and allowed_url(url):
            auto = catalog_license and item["key"].lower() in {"groups.csv", "public_groups.csv", "telegram_groups.csv"}
            yield Finding(f"{metadata['title']} · {item['key']}", f"https://zenodo.org/records/{record['id']}",
                          url, suffix, license, catalog_license=auto)


def zenodo(query, cursor, get):
    page = int(cursor or 1)
    records = get("https://zenodo.org/api/records", q=f"({query}) AND access_right:open", size=10, page=page)["hits"]["hits"]
    findings = [file for record in records for file in zenodo_files(record)]
    return findings, str(page + 1) if len(records) == 10 and page < 20 else ""


def kaggle(query, cursor, get):
    base = "https://www.kaggle.com/api/v1/datasets"
    page = int(cursor or 1)
    datasets = get(base + "/list", search=query, page=page)
    findings = []
    for dataset in datasets[:5]:
        ref = dataset["ref"]
        metadata = get(base + "/list/" + quote(ref))
        for item in metadata.get("datasetFiles", metadata.get("files", [])):
            name = item.get("name", "")
            if catalog_file(name, ref):
                findings.append(Finding(name, f"https://www.kaggle.com/datasets/{ref}",
                                        f"{base}/download/{ref}/{quote(name)}", format_of(name), dataset.get("licenseName", "")))
    return findings, str(page + 1) if datasets and page < 20 else ""


def wikimedia(query, cursor, get):
    wiki = "ru" if re.search("[а-я]", query, re.I) else "en"
    payload = get(f"https://{wiki}.wikipedia.org/w/api.php", action="query", list="exturlusage", format="json",
                  euquery="t.me", euprotocol="https", eunamespace="0", eulimit=25,
                  **({"eucontinue": cursor} if cursor else {}))
    findings = []
    for link in payload["query"]["exturlusage"]:
        url = urlsplit(link["url"])
        username = url.path.strip("/")
        if url.netloc == "t.me" and re.fullmatch(r"[A-Za-z0-9_]{5,32}", username) and not url.query:
            findings.append(Finding(link["title"], f"https://{wiki}.wikipedia.org/?curid={int(link['pageid'])}",
                                    "", "link", username=username.lower()))
    return findings, payload.get("continue", {}).get("eucontinue", "")


ADAPTERS = dict(zip(PROVIDERS, (github, huggingface, zenodo, kaggle, wikimedia), strict=True))
