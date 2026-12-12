import time


class RequestLoggingMiddleware:
    """Prints method, path, status code and time taken for every request.

    Example console line:
        [REQUEST] POST /api/documents/ -> 201 (38.42 ms)
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        start = time.perf_counter()
        response = self.get_response(request)
        elapsed_ms = (time.perf_counter() - start) * 1000
        print(f"[REQUEST] {request.method} {request.get_full_path()} -> {response.status_code} ({elapsed_ms:.2f} ms)")
        return response
