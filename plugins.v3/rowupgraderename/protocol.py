"""The selected wire protocol is independent of both application versions."""
PROTOCOL = 4


def compatible(payload):
    selected = payload.get("protocol")
    if type(selected) is int and selected == PROTOCOL:
        return True
    # A discovery request can advertise alternatives. Commands must use the selected format.
    offered = payload.get("protocols")
    return (payload.get("check") is True and isinstance(offered, list)
            and all(type(p) is int and p > 0 for p in offered) and PROTOCOL in offered)
