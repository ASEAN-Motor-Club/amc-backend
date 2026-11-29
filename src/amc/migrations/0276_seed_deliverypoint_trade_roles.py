from django.db import migrations

# Frozen snapshot of the GUID→role map as of this migration. Kept inline (not
# imported from amc.trade_roles) so the migration stays immutable: a later edit
# to the live map must ship its own data migration, not silently alter this one.
IMPORT_GUIDS = {
    "9456d1a04f860d2733dfe6a0d5392985",  # Dasa Coal Import
    "889a69004c7d2d9a9486e1ad466238ef",  # Dasa Iron Ore Import
}
EXPORT_GUIDS = {
    "539345ab47a72bfeccfe249143a245d6",  # Dasa Coal Export
    "e8295a9d4ff492092483ebbc66ae9080",  # Jeju Coal Export
    "6596fda643e30bc19e6cb6af2bec2bc7",  # Dasa General Cargo Export
    "604c378e4b5672274c5ce0b00c91fdcc",  # Jeju General Cargo Export
    "22797b7a4bfa353bfbb06a80bbc2ea9a",  # Dasa Grain Export
    "125e8a29474dccd0f8e7bcae4219e188",  # Jeju Grain Export
    "ee0baf554278fd5d3148e8aa53e25362",  # Dasa Log Export
    "c0ab0d5145bbaa802461509da46f1ced",  # Jeju Log Export
}
BOTH_GUIDS = {
    "b386b05247268725b924ba9aa5d1e387",  # Jeju Container Terminal 1
    "40d01fc4486e461eb445d796c388196c",  # Jeju Container Terminal 2
    "92a83a0749cdc9826df78296e83129f7",  # Container Export Import
    "147a83c049b74779b88aea89d40abd74",  # Dasa Container Terminal
}


def seed(apps, schema_editor):
    DeliveryPoint = apps.get_model("amc", "DeliveryPoint")
    for role, guids in (
        ("IM", IMPORT_GUIDS),
        ("EX", EXPORT_GUIDS),
        ("BO", BOTH_GUIDS),
    ):
        DeliveryPoint.objects.filter(guid__in=guids).update(trade_role=role)


class Migration(migrations.Migration):

    dependencies = [
        ("amc", "0275_deliverypoint_trade_role"),
    ]

    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
