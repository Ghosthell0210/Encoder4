"""Tests unitarios para el generador de changelog profesional de actualizaciones."""

from __future__ import annotations

import unittest
import sys
from pathlib import Path

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

from core.git_updater import format_update_channel_announcement


class TestChangelogGenerator(unittest.TestCase):
    def test_changelog_all_categories(self):
        summary = (
            "✨ **Añadido:** Soporte para juegos de PC con Gamezfull\n"
            "♻️ **Mejorado:** Motor de descargas con reintentos automáticos\n"
            "🔧 **Corregido:** Error al cancelar subidas MTProto en fast_transfer\n"
            "🗑️ **Quitado:** Botones redundantes en canales públicos\n"
            "📌 Versión `abc1234` · 3 archivo(s)"
        )
        msg = format_update_channel_announcement(summary)
        self.assertIn("🚀 Actualización del bot", msg)
        self.assertIn("✨ Novedades", msg)
        self.assertIn("⚡ Mejoras", msg)
        self.assertIn("🛠 Correcciones", msg)
        self.assertIn("🗑 Eliminaciones", msg)
        self.assertIn('📦 Versión: "abc1234"', msg)
        self.assertIn("📁 Cambios: 3 archivos modificados", msg)
        self.assertIn("🟢 Bot actualizado y operativo", msg)

    def test_changelog_omits_empty_categories(self):
        summary = (
            "🔧 **Corregido:** Corrección de estabilidad en conexiones\n"
            "📌 Versión `99ff88a` · 1 archivo(s)"
        )
        msg = format_update_channel_announcement(summary)
        self.assertIn("🛠 Correcciones", msg)
        self.assertNotIn("✨ Novedades", msg)
        self.assertNotIn("🗑 Eliminaciones", msg)
        self.assertIn('📦 Versión: "99ff88a"', msg)

    def test_changelog_empty_summary_fallback(self):
        msg = format_update_channel_announcement("")
        self.assertIn("🚀 Actualización del bot", msg)
        self.assertTrue("🛠 Correcciones" in msg or "⚡ Mejoras" in msg)
        self.assertIn("🟢 Bot actualizado y operativo", msg)
