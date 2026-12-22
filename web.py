from http import HTTPStatus

import urllib3


def download(url: str, label: str, content_type: str) -> bytes:
    response = urllib3.request(
        "GET",
        url,
        timeout=urllib3.Timeout(connect=10, read=30),
        retries=urllib3.Retry(
            total=3, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504)
        ),
    )
    if response.status != HTTPStatus.OK:
        raise RuntimeError(f"{label}: HTTP {response.status}")
    if response.headers.get("Content-Type", "").split(";")[0].lower() != content_type:
        raise ValueError(f"{label}: expected {content_type}")
    return response.data
