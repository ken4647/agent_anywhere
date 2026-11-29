import os


def configure(proxy: str | None) -> None:
    if proxy:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            os.environ[key] = proxy
    bypass = os.getenv("no_proxy") or os.getenv("NO_PROXY") or ""
    if bypass != "*":
        bypass = ",".join(filter(None, (bypass, "novac2c.cdn.weixin.qq.com")))
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = bypass
