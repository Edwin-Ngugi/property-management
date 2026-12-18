

import os
import re
import sys
import django

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# Auto-detect Django settings module from manage.py if not already set
if not os.environ.get("DJANGO_SETTINGS_MODULE"):
    manage_py = os.path.join(BASE_DIR, "manage.py")
    detected = None
    if os.path.exists(manage_py):
        with open(manage_py, "r", encoding="utf-8") as f:
            content = f.read()
        match = re.search(
            r"""setdefault\\(\\s*['"]DJANGO_SETTINGS_MODULE['"]\\s*,\\s*['"]([^'"]+)['"]\\s*\\)""",
            content,
        )
        if match:
            detected = match.group(1)
    os.environ["DJANGO_SETTINGS_MODULE"] = detected or "project.settings"

django.setup()

from properties.models import Lease, Unit

calculate_move_in_charges = None
for mod_path in ("tenants.views", "tenants.views_4", "tenants.views_5", "tenants.utils"):
    try:
        mod = __import__(mod_path, fromlist=["calculate_move_in_charges"])
        if hasattr(mod, "calculate_move_in_charges"):
            calculate_move_in_charges = getattr(mod, "calculate_move_in_charges")
            break
    except ImportError:
        continue

lease = Lease.objects.select_related("unit", "unit__property").get(id=3)
u = lease.unit
p = u.property

print("unit.one_month_deposit:", getattr(u, "one_month_deposit", None))
print("unit.water_electricity_deposit:", getattr(u, "water_electricity_deposit", None))
print("prop.requires_utility_deposit:", getattr(p, "requires_utility_deposit", None))
print("prop.utility_deposit_amount:", getattr(p, "utility_deposit_amount", None))
print("prop.water_electricity_deposit:", getattr(p, "water_electricity_deposit", None))

if calculate_move_in_charges:
    print("calculate_move_in_charges:", calculate_move_in_charges(lease, u))
else:
    print("calculate_move_in_charges: not found in checked modules; adjust import path.")


with open("check_move_in_charges_clean.py", "w", encoding="utf-8") as f:
    f.write(code)

print("Wrote check_move_in_charges_clean.py")


