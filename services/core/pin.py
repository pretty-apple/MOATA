from core.auth import keyed_hash


def boarding_pin(pin_ref: str) -> str:
    return f"{int(keyed_hash(f'boarding-pin:{pin_ref}'), 16) % 10_000:04}"
