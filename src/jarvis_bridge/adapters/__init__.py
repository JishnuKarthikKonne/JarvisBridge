"""Adapter contracts and implementations for JarvisBridge."""

from jarvis_bridge.adapters.base import AdapterHealth, BridgeAdapter
from jarvis_bridge.adapters.files import FilesAdapter
from jarvis_bridge.adapters.gmail import (
    GmailAdapter,
    GmailCliTransport,
    GmailOAuthRestTransport,
    MockGmailTransport,
)
from jarvis_bridge.adapters.outlook import (
    MockOutlookTransport,
    OutlookAdapter,
    OutlookGraphTransport,
)
from jarvis_bridge.adapters.screen import (
    MockScreenBackend,
    ScreenAdapter,
    WindowsScreenBackend,
)
from jarvis_bridge.adapters.whatsapp import (
    MockWhatsAppTransport,
    WhatsAppAdapter,
    WhatsAppCloudTransport,
)

__all__ = [
    "AdapterHealth",
    "BridgeAdapter",
    "FilesAdapter",
    "GmailAdapter",
    "GmailCliTransport",
    "GmailOAuthRestTransport",
    "MockGmailTransport",
    "MockOutlookTransport",
    "MockScreenBackend",
    "MockWhatsAppTransport",
    "OutlookAdapter",
    "OutlookGraphTransport",
    "ScreenAdapter",
    "WhatsAppAdapter",
    "WhatsAppCloudTransport",
    "WindowsScreenBackend",
]
