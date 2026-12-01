"""Endpoints and code tables for the Ads Transparency Center RPC API."""

RPC_BASE = "https://adstransparency.google.com/anji/_/rpc"
SEARCH_ENDPOINT = f"{RPC_BASE}/SearchService/SearchCreatives"
DETAIL_ENDPOINT = f"{RPC_BASE}/LookupService/GetCreativeById"
GEO_ENDPOINT = f"{RPC_BASE}/GeoTargetService/GetLocationDataByCriterionIds"

# Country code -> Google Ads geo criterion ID
REGION_CODES = {
    "AU": 2036,
    "US": 2840,
    "GB": 2826,
    "CA": 2124,
    "NZ": 2554,
    "ID": 2360,
}

# "political" sends Google's verified political-ads filter; "all" omits it.
TOPICS = ("political", "all")

AD_FORMATS = {1: "Text", 2: "Image", 3: "Video"}

AGE_BRACKETS = {
    1: "18-24", 2: "25-34", 3: "35-44", 4: "45-54",
    5: "55-64", 6: "65+", 7: "Unknown age",
}

GENDER_MAP = {1: "Men", 2: "Women", 3: "Unknown gender"}

DEFAULT_HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": "https://adstransparency.google.com/",
    "Origin": "https://adstransparency.google.com",
}

MAX_PAGE_SIZE = 100  # API returns empty for sizes > ~110
DETAIL_WORKERS = 4  # ads in flight at once; the per-host RateLimiter does the pacing
TRANSCRIPT_CONCURRENCY = 10
MAX_RETRIES = 3
