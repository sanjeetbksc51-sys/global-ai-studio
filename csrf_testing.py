"""Test helper: get a real CSRF token the way a browser does."""
import json
import urllib.request


def csrf_headers(base, cookie="", opener=None):
    """With an opener its cookie jar is used; otherwise cookie is a header
    string and the returned headers include the merged Cookie."""
    request = urllib.request.Request(
        base + "/api/csrf", headers={"Cookie": cookie} if cookie else {})
    # Not urlopen: several tests replace it with a fake Gemini.
    fetch = opener.open if opener else urllib.request.build_opener().open
    with fetch(request, timeout=10) as response:
        headers = {"X-CSRF-Token": json.load(response)["token"]}
        new_cookie = response.headers.get("Set-Cookie")
    if opener is None:
        parts = [cookie] if cookie else []
        if new_cookie:
            parts.append(new_cookie.split(";")[0])
        headers["Cookie"] = "; ".join(parts)
    return headers
