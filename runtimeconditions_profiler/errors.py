class RuntimeConditionsError(Exception):
    def __init__(
        self,
        message: str,
        stage: str = "profile",
        location: str | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.location = location

    def __str__(self) -> str:
        location = f"{self.location}: " if self.location else ""
        return f"error: {self.stage}: {location}{self.args[0]}"
