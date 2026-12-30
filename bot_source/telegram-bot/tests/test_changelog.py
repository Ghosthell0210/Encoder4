"""Tests unitarios para el generador de changelog profesional de actualizaciones."""

from __future__ import annotations

import unittest
import sys
from pathlib import Path

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

from core.git_updater import (
    choose_update_channel_summary,
    format_bundled_release_announcement,
    format_update_channel_announcement,
    summarize_update_changes,
)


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

    def test_changelog_empty_summary_is_not_published(self):
        self.assertEqual(format_update_channel_announcement(""), "")

    def test_current_update_summary_overrides_old_bundled_notes(self):
        old_release = {
            "release_id": "old-release",
            "novedades": ["Función antigua que no pertenece a esta actualización."],
        }
        selected = choose_update_channel_summary(
            pending_summary="🔧 **Corregido:** Se corrigió el panel de cola.",
            bundled_note=old_release,
            use_bundled_note=True,
        )
        self.assertIn("panel de cola", selected)
        self.assertNotIn("Función antigua", selected)

    def test_external_git_summary_overrides_bundled_notes(self):
        old_release = {
            "release_id": "old-release",
            "novedades": ["Función antigua."],
        }
        selected = choose_update_channel_summary(
            external_summary="✨ **Añadido:** Nuevo buscador de libros.",
            bundled_note=old_release,
            use_bundled_note=True,
        )
        self.assertIn("Nuevo buscador de libros", selected)
        self.assertNotIn("Función antigua", selected)

    def test_bundled_notes_are_only_used_for_new_release(self):
        release = {
            "release_id": "new-release",
            "novedades": ["Nueva función publicada."],
        }
        selected = choose_update_channel_summary(
            bundled_note=release,
            use_bundled_note=True,
        )
        self.assertIn("Nueva función publicada", selected)

    def test_stale_bundled_notes_are_not_used_without_new_release(self):
        release = {
            "release_id": "old-release",
            "novedades": ["Función antigua."],
        }
        selected = choose_update_channel_summary(bundled_note=release)
        self.assertNotIn("Función antigua", selected)
        self.assertEqual(selected, "")

    def test_empty_bundled_release_notes_do_not_create_generic_announcement(self):
        self.assertEqual(format_bundled_release_announcement({"release_id": "latest"}), "")
        self.assertEqual(
            choose_update_channel_summary(
                bundled_note={"release_id": "latest"},
                use_bundled_note=True,
            ),
            "",
        )

    def test_bundled_release_without_version_does_not_show_latest(self):
        msg = format_bundled_release_announcement(
            {"novedades": ["Se añadió el buscador de libros."]}
        )
        self.assertIn('📦 Versión: "sin etiqueta"', msg)
        self.assertNotIn('"latest"', msg)

    def test_missing_summary_never_creates_generic_announcement(self):
        self.assertEqual(choose_update_channel_summary(), "")

    def test_change_summary_without_evidence_stays_empty(self):
        self.assertEqual(summarize_update_changes(), "")
