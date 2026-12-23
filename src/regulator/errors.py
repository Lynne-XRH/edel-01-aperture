class Refusal(Exception):
    """Stable error codes only. Never embed source content in an exception."""

    def __init__(self, code: str, status: int = 422):
        self.code = code
        self.status = status
        super().__init__(code)
