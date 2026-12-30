# SPDX-License-Identifier: GPL-3.0-only
app_name = "daybox_pay_example"
app_title = "DayBox Pay Example"
app_publisher = "Tridz Technologies"
app_description = "Example card-terminal add-on for DayBox"
app_license = "GPL-3.0-only"
required_apps = ["daybox_adapter"]

# The one line that plugs a connector into DayBox. Its class `name` is what daybox_card_terminal.connector selects.
daybox_terminal_connectors = ["daybox_pay_example.connector.LocalBridge"]
