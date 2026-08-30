"""Shared library used by every Kompass microservice.

This is not a sixth service. Docker copies this folder into each container
so all services share the same config, login tokens, database helpers,
RabbitMQ event format, and HTTP client calls.
"""
