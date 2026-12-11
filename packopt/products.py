"""
Saved product library: store each product's dimensions, weight and packing
preferences once, then build orders by product name.

Stored as JSON at $PACKOPT_PRODUCTS, or ~/.packopt/products.json by default.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

_FIELDS = ("l", "w", "h", "weight")


def _path() -> Path:
    return Path(os.environ.get("PACKOPT_PRODUCTS", Path.home() / ".packopt" / "products.json"))


def _key(name: str) -> str:
    return " ".join(name.lower().split())


def load() -> dict:
    p = _path()
    if not p.exists():
        return {}
    with open(p) as f:
        return json.load(f)


def _write(data: dict) -> None:
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, p)  # atomic: never leaves a half-written file


def save(product: dict) -> dict:
    name = str(product.get("name", "")).strip()
    if not name:
        raise ValueError("A product needs a name")
    rec = {"name": name}
    for k in _FIELDS:
        v = float(product[k])
        if v <= 0 and k != "weight":
            raise ValueError(f"{k} must be greater than 0")
        rec[k] = v
    rec["this_side_up"] = bool(product.get("this_side_up", False))
    rec["wrap"] = str(product.get("wrap", "none"))
    rec["shape"] = str(product.get("shape", "rigid"))
    if product.get("compress") is not None:
        rec["compress"] = float(product["compress"])
    for extra in ("sku", "notes"):
        if product.get(extra):
            rec[extra] = str(product[extra])
    data = load()
    data[_key(name)] = rec
    _write(data)
    return rec


def delete(name: str) -> bool:
    data = load()
    if data.pop(_key(name), None) is None:
        return False
    _write(data)
    return True


def get(name: str) -> dict | None:
    data = load()
    hit = data.get(_key(name))
    if hit:
        return hit
    for rec in data.values():  # also match by SKU
        if rec.get("sku") and _key(rec["sku"]) == _key(name):
            return rec
    return None


def resolve(items: list[dict]) -> list[dict]:
    """Fill in saved values for any item given only as {"product": name, "qty": n}.

    Values given explicitly on the item win over the saved ones.
    """
    out = []
    for it in items:
        ref = it.get("product") or (it.get("name") if not all(k in it for k in _FIELDS) else None)
        if ref:
            rec = get(ref)
            if rec is None:
                raise ValueError(f"No saved product called '{ref}'. Save it first or give "
                                 "l, w, h and weight.")
            merged = {**rec, **{k: v for k, v in it.items() if k != "product"}}
            merged.setdefault("qty", 1)
            out.append(merged)
        else:
            out.append(it)
    return out
