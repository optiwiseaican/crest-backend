from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    DATA_STORE_PATH: str = "data/data_store.json"
    TICK_INTERVAL_SEC: float = 0.2
    USE_DUMMY_DATA: bool = True  # Set to False to use real ADS1115 sensor

    # pydantic v2 configuration
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
    )

settings = Settings()