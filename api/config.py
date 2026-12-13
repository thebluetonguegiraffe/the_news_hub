from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    PROJECT_NAME: str = "The News HUB API"
    VERSION: str = "1.0.0"
    API_ACCESS_TOKEN: str | None = None
    ENABLE_TOKEN_AUTH: bool = False
    ALLOWED_ORIGINS: list[str] = [
        "http://localhost:3000",
        "https://the-news-hub.thebluetonguegiraffe.dev",
    ]
    # Every Vercel preview deploy and every subdomain of the production host.
    # The browser's actual Origin only matters for the preflight match, and a
    # blanket allow_origin_regex keeps a one-off preview from failing CORS
    # without having to list each generated URL by hand.
    ALLOWED_ORIGIN_REGEX: str = (
        r"https://([a-z0-9-]+\.)*thebluetonguegiraffe\.dev"
        r"|https://[a-z0-9-]+\.vercel\.app"
    )


settings = Settings()
