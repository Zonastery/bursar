"""Compare the installed wheel's migration tree and starter with the release checkout."""

from pathlib import Path

import bursar
import bursar.storage
import bursar.telemetry.opentelemetry
from bursar.providers.types import SavedPaymentChargeParams

source = Path("python/src/bursar")
installed = Path(bursar.__file__).parent


def migrations(root: Path) -> dict[Path, bytes]:
    return {path.relative_to(root): path.read_bytes() for path in (root / "sql").rglob("*.sql")}


expected = migrations(source)
actual = migrations(installed)
if not expected:
    raise SystemExit(f"No SQL migrations in {source}")
for path in sorted(expected.keys() | actual.keys()):
    if expected.get(path) != actual.get(path):
        raise SystemExit(f"Installed wheel differs from the checkout at {path}")
if (installed / "starter.yaml").read_bytes() != (source / "starter.yaml").read_bytes():
    raise SystemExit("Installed wheel differs from the checkout at starter.yaml")

charge = SavedPaymentChargeParams(
    customer_id="customer",
    payment_method_id="method",
    product_id="product",
    quantity=1,
    expected_amount_minor=500,
    expected_currency="USD",
    expected_tax_behavior="exclusive",
    metadata={},
    idempotency_key="recharge:1",
)
assert charge.expected_amount_minor == 500
