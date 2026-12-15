class RoutingError(Exception):
    """An error that maps directly onto an HTTP error response."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status
