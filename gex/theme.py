"""Color roles shared by Tk and Matplotlib."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Palette:
    name: str
    ground: str
    panel: str
    card: str
    raised: str
    rule: str
    border: str
    text: str
    muted: str
    hint: str
    blue: str
    gold: str
    up: str
    down: str
    up_text: str
    down_text: str
    up_bg: str
    down_bg: str
    selected: str
    primary: str
    primary_text: str
    hover: str
    label_bg: str
    grid: str

    def other(self):
        return DARK if self.name == "light" else LIGHT


LIGHT = Palette(
    name="light", ground="#F5F7FA", panel="#FFFFFF", card="#FFFFFF", raised="#F1F5F9",
    rule="#E2E8F0", border="#CBD5E1", text="#0F172A", muted="#475569", hint="#64748B",
    blue="#2563EB", gold="#D97706", up="#059669", down="#E11D48",
    up_text="#047857", down_text="#B91C1C", up_bg="#ECFDF5", down_bg="#FEF2F2",
    selected="#EFF6FF", primary="#1D4ED8", primary_text="#FFFFFF", hover="#DBEAFE",
    label_bg="#FFFFFF", grid="#E2E8F0",
)
DARK = Palette(
    name="dark", ground="#0C0D0F", panel="#15171A", card="#0C0D0F", raised="#24272C",
    rule="#31343A", border="#414751", text="#F1F3F5", muted="#A6ACB4", hint="#A6ACB4",
    blue="#84B3EE", gold="#E8BA75", up="#63CB9C", down="#FF8192",
    up_text="#63CB9C", down_text="#FF8192", up_bg="#193229", down_bg="#37252B",
    selected="#24272C", primary="#E9EAEB", primary_text="#0C0D0F", hover="#363A42",
    label_bg="#12151C", grid="#42454B",
)


def palette(name=None):
    return DARK if name == "dark" else LIGHT
