from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    DATA_STORE_PATH: str = "data/data_store.json"
    TICK_INTERVAL_SEC: float = 0.2
    
    # Dummy Sensor Configuration
    FORCE_DUMMY_MODE: bool = False  # Set to True to always use dummy sensors
    DUMMY_SENSOR_COUNT: int = 5  # Number of dummy sensors to generate (1-20)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
    )

settings = Settings()