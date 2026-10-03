"""Test-process startup guard: fail any attempt to use network sockets."""
import socket


def blocked(*args, **kwargs):
    raise RuntimeError('Network access is prohibited during offline tests')

socket.socket.connect = blocked
socket.socket.connect_ex = blocked
socket.create_connection = blocked
