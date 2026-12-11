# PackOpt — right-sized packaging optimizer

Stops small items from shipping in big boxes. Give it item dimensions and weights;
it packs them in 3D against your carton catalog and returns the box with the
lowest **total landed cost** (box + void fill + shipping on dimensional weight)
or the lowest **CO2e**, plus a right-sized custom-box suggestion.

## What it calculates

| Metric | How |
|---|---|
| Search | Every box's cost and CO2e is known before packing, so boxes are tried best-score first after a quick size check, and the search stops once the best 5 that fit are found |
| Fit | 3D extreme-point packing (corners plus points slid back into gaps behind and below items), all 6 rotations (or upright-only with `this_side_up`), ≥60% base support, a side gap (`padding_cm`) and a top/bottom cushion (`cushion_cm`) |
| Shape | Per item: `rigid`, `soft`, `round`, `fragile`, `irregular` (see below) |
| Mailers | Poly mailers (soft items only) and padded mailers (soft and rigid items): no cardboard, no void fill, billed at their filled height |
| Wrap | Per item: `none`, `paper`, `bubble`, `bubble2`. The wrap thickness is added to every side before packing, and its sheet area, cost, weight and CO2e are counted |
| Box cost | Unit cost from your catalog |
| Void fill | Empty litres × fill cost per litre |
| Shipping | `ship_base + ship_per_kg × max(actual kg, outer volume / dim_divisor)` |
| Corrugate | Regular slotted carton blank area × board grammage |
| CO2e | Board kg × emission factor + billable kg × km × transport factor |
| Bundle wrap | `bundle_wrap`: stack all pieces into one compact block, wrap the block, pack it as one parcel. Per-item wraps still apply inside. Falls back to a multi-box split if the bundle fits no carton |
| Instructions | Wrapping steps, then layer-by-layer placement (position and pose), void fill and cushioning, for the packer |
| Custom box | Tightest packing + padding, priced from your catalog's average board cost (+15%) |

If nothing in the catalog fits, it splits the order across several boxes.

### Item shapes

Every item is still packed as a block (its length × width × height), and its shape
changes how that block is treated:

| Shape | Examples | Rules |
|---|---|---|
| `rigid` (default) | boxes, books, electronics | packed as a solid block |
| `soft` | clothing, textiles | can be pressed down by `compress` (default 30%, max 60%) of its height; packed last so it fills gaps; makes poly and padded mailers eligible |
| `round` | bottles, jars, tubes | packed as its bounding block, but fill % and void fill use the true round volume (π/4) |
| `fragile` | pottery, glass | always at least one layer of bubble wrap; `clearance_cm` (default 2.5 cm) kept around it, on top of the side gap and wrap; nothing may rest on it; optional box-inside-a-box |
| `irregular` | statues, odd shapes | `clearance_cm` kept around it and nothing may rest on it; no wrap forced |

**Box inside a box** (`double_box: true`): for orders with a fragile item, the inner box
is placed in the cheapest catalog box that leaves `double_gap_cm` (default 5 cm) all
round. Cost and CO2e include both boxes, the extra void fill and shipping on the outer
box. If no catalog box can hold an inner box that fits, the order ships single-boxed and
the result carries a `double_box_note`.
All assumptions are in `DEFAULT_SETTINGS` in `packopt/engine.py` — replace them with
your carrier rates and supplier prices.

## Use as an MCP server (Claude Desktop / Claude Code)

```bash
pip install -e .
```

Claude Desktop `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "packopt": {
      "command": "packopt-mcp",
      "env": { "PACKOPT_BOXES": "/path/to/my_boxes.json" }
    }
  }
}
```

Claude Code: `claude mcp add packopt -- packopt-mcp`

`PACKOPT_BOXES` is optional; see `examples/my_boxes.json` for the format.

### Tools

- `optimize_packaging(items, boxes?, current_box?, objective?, padding_cm?, distance_km?, settings?)`
- `compare_box(items, box_name)` — does it fit, and what would switching save?
- `batch_audit(orders)` — savings across many orders, for a sustainability report
- `save_product(name, l, w, h, weight, this_side_up?, wrap?, shape?, compress?, sku?)`, `list_products()`, `delete_product(name)`
- `get_box_catalog()`, `get_shape_types()`, `get_wrap_types()`, `get_default_settings()`

### Saved products

Save a product once, then order by name or SKU:

```
save_product("Ceramic mug", 12, 9, 10, 0.35, this_side_up=True, wrap="bubble", sku="MUG-01")
optimize_packaging(items=[{"product": "MUG-01", "qty": 2}, {"product": "Tea tin"}], bundle_wrap="paper")
```

Products are stored in `~/.packopt/products.json` (or `PACKOPT_PRODUCTS`).

Wrap options are set per item, e.g.
`{"name": "Wine glass", "l": 9, "w": 9, "h": 22, "weight": 0.25, "qty": 2, "this_side_up": true, "wrap": "bubble2"}`.
To change wrap specs or add your own (e.g. foam sleeves), pass
`settings={"wraps": {"foam": {"label": "Foam sleeve", "thickness_cm": 0.5, "area_factor": 1.1, "kg_per_m2": 0.03, "cost_per_m2": 0.35, "co2_per_kg": 3.0}}}`.

Example prompt once connected:
> "I'm shipping 2 mugs (12×9×10 cm, 350 g, keep upright, double bubble wrap) and a tea tin (8×8×12, 200 g, paper wrap).
> We use the Large box today. What should we use and how much do we save?"

## Use as a Python library

```python
from packopt.engine import optimize
r = optimize(
    items=[{"name": "Mug", "l": 12, "w": 9, "h": 10, "weight": 0.35, "qty": 2, "this_side_up": True}],
    current_box="Large",
    settings={"objective": "balanced"},
)
print(r["recommendation"]["metrics"]["box"], r["savings_vs_current"])
```

## Web app

`web/index.html` is a self-contained browser version of the same engine with a 3D
view of the packed box. Open it in any browser — no server needed.

Saved products: when the page is opened on claude.ai, products are stored per person
under their Claude account and sync across devices. Opened as a plain file, they are
kept in that browser only.

### Adding "Sign in with Google" for a self-hosted version

The claude.ai page signs people in with their Claude account. To host the app yourself
with Google sign-in you need a small backend: register an OAuth client in Google Cloud
Console, verify the Google ID token on your server (e.g. `google-auth` in Python or
Firebase Auth / Supabase Auth / Auth.js), and store products per user ID in a database.
The engine and `products.py` can be reused as-is behind that API.

## Run tests

```bash
python -m unittest discover tests     # unit tests + shared test orders (Python engine)
node tests/web_engine.test.mjs        # the web app's engine against the same orders
```

The Python engine and the web app's JavaScript engine are two copies of the same
algorithm. `tests/golden/cases.json` holds 76 orders with the expected box, costs and
exact item positions; both engines must reproduce them. GitHub Actions runs both on
every push. After an intentional change to packing or pricing, regenerate with
`python tests/golden/generate.py`, review the diff and commit it.

### How the packer searches

1. Pieces are tried in three fixed orders (largest volume, longest side, largest face).
2. For orders of up to 40 pieces, if none of those fit, the same three orders are retried
   preferring the other rotation when two are equally good, then six seeded shuffled orders. The seed sequence is identical in both engines, so results stay the same.
3. Each piece goes to the spot and rotation that keeps the packed block smallest, then
   lowest and flattest. Spots that cannot beat the current best skip the collision checks.

## Ideas for next steps

- Pull carrier rates live (FedEx/UPS/DHL rate APIs) instead of the flat formula
- Read orders from Shopify / WooCommerce and run `batch_audit` nightly
- Learn the ideal catalog: cluster historical orders to choose the 6–8 box sizes
  that minimize total void across your real order mix
- Add mailer bags / padded envelopes as "box" types with near-zero dim weight
