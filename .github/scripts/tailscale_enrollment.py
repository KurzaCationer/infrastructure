"""Issue and revoke a one-hour key using the node's separate OIDC identity."""
import json
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

API = "https://api.tailscale.com/api/v2"
env = os.environ


def request(url, token, method="GET", body=None):
    req = Request(url, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if body and token:
        req.data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    elif body:
        req.data = urlencode(body).encode()
    try:
        with urlopen(req, timeout=30) as response:
            return {} if method == "DELETE" else json.load(response)
    except HTTPError as error:
        if method == "DELETE" and error.code == 404:
            return
        sys.exit(f"{method} {req.host} returned HTTP {error.code}")
    except (URLError, TimeoutError, ValueError):
        sys.exit(f"Invalid response from {req.host}")


def secret(value):
    if not value or not value.isprintable():
        sys.exit("Missing or invalid credential")
    print("::add-mask::" + value.replace("%", "%25"), flush=True)
    return value


def main(operation):
    base = env["ACTIONS_ID_TOKEN_REQUEST_URL"]
    url = base + ("&" if "?" in base else "?") + urlencode({"audience": env["TS_NODE_AUDIENCE"]})
    jwt = secret(request(url, env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"])["value"])
    token = secret(request(API + "/oauth/token-exchange", None, "POST",
                           {"client_id": env["TS_NODE_CLIENT_ID"], "jwt": jwt})["access_token"])
    keys = API + "/tailnet/-/keys"
    if operation == "revoke":
        request(keys + "/" + quote(env["TS_NODE_KEY_ID"], safe=""), token, "DELETE")
    elif operation == "create":
        node_tag = env.get("TS_NODE_TAG", "tag:kurza-cluster")
        node = {"tags": [node_tag], "reusable": False, "ephemeral": False, "preauthorized": True}
        result = request(keys, token, "POST", {"expirySeconds": 3600,
                                              "capabilities": {"devices": {"create": node}}})
        if not result["id"] or not result["id"].isprintable():
            sys.exit("Invalid key ID")
        with open(env["GITHUB_OUTPUT"], "a") as out:
            print("key_id=" + result["id"], file=out)
            print("auth_key=" + secret(result["key"]), file=out)
    else:
        sys.exit("Expected create or revoke")


if __name__ == "__main__":
    main(sys.argv[1])
