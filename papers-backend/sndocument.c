// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * Supernote documents (.note / .mark) for GNOME Papers.
 *
 * A Papers document backend: a shared object exporting exactly one symbol,
 * pps_backend_query_type(), returning the GType of a PpsDocument subclass.
 * Papers discovers it through a *.papers-backend descriptor and loads it with
 * GModule (see supernote.papers-backend next to this file).
 *
 * Everything is decoded **in process**.  The container format, the RATTA_RLE
 * bitmaps and the highlight metadata are implemented here, and a .mark's PDF
 * page is rasterised by loading Papers' own PDF backend module and using its
 * PpsDocument.  No subprocesses are involved: Ubuntu's AppArmor profile for
 * Papers grants almost no exec permissions and denies reading user-owned *.py*
 * files, so a backend that shells out to snview.py can never work there.
 *
 * The algorithms mirror snformat.py in ../ , which is verified pixel-for-pixel
 * against supernotelib; probe.c renders pages through this module and compares
 * them with that reference.
 *
 * Build:   ./build.sh
 * Install: ./install-system.sh   (one sudo command, into the backend dir that
 *                                 abstractions/base already allows)
 */

#define _GNU_SOURCE
#define __PPS_PAPERS_DOCUMENT_H_INSIDE__
#define PAPERS_COMPILATION

#include <dlfcn.h>
#include <glib.h>
#include <glib/gstdio.h>
#include <gio/gio.h>
#include <cairo.h>
#include <gdk-pixbuf/gdk-pixbuf.h>
#include <gmodule.h>
#include <json-glib/json-glib.h>
#include <math.h>
#include <string.h>

#include "pps-document.h"

/* Device pixel grid the pages are stored in: 1920 px across an A4 width. */
#define SN_DPI 232.3
#define SN_TRANSPARENT 0xFF
#define SN_HL_ALPHA 0.42

/* highlight tints by colorType (the files seen so far only use 0) */
static const guint8 SN_HL_COLORS[5][3] = {
	{ 255, 226, 92 }, { 120, 220, 130 }, { 120, 190, 255 },
	{ 255, 150, 190 }, { 255, 180, 100 },
};

/* ---- data model ---------------------------------------------------------- */

typedef struct {
	gchar *name;            /* MAINLAYER, BGLAYER, ... */
	gchar *protocol;        /* RATTA_RLE */
	gchar *kind;            /* NOTE | MARK */
	const guint8 *bitmap;   /* points into the mapped file */
	gsize bitmap_len;
} SnLayer;

typedef struct {
	gint number;            /* PAGE<n>, 1-based */
	gchar *style;           /* PAGESTYLE */
	gchar *layer_seq;       /* LAYERSEQ */
	gchar *orientation;     /* ORIENTATION */
	GPtrArray *layers;      /* SnLayer* */
} SnPage;

typedef struct {
	GBytes *bytes;
	const guint8 *data;
	gsize len;

	gchar *type;            /* "note" or "mark" */
	gint version;           /* 20260016 */
	gint width, height;     /* device pixels */

	SnPage **pages;         /* indexed by PAGE number; NULL when absent */
	gint max_page;
	gint n_pages;

	gboolean has_highlights;
	JsonNode *annotations;
} SnDoc;

static inline guint32
rd_u32 (const guint8 *p)
{
	return (guint32) p[0] | ((guint32) p[1] << 8) | ((guint32) p[2] << 16) |
	       ((guint32) p[3] << 24);
}

/* [len:u32le][payload] at `address` */
static gboolean
sn_block (const SnDoc *doc, guint32 address, const guint8 **payload, guint32 *length)
{
	if (address == 0 || (gsize) address + 4 > doc->len)
		return FALSE;
	guint32 size = rd_u32 (doc->data + address);
	if ((gsize) address + 4 + size > doc->len)
		return FALSE;
	*payload = doc->data + address + 4;
	*length = size;
	return TRUE;
}

/* "<KEY:VALUE><KEY:VALUE>..." -> key -> GPtrArray of values */
static GHashTable *
sn_meta_parse (const guint8 *payload, guint32 length)
{
	GHashTable *meta = g_hash_table_new_full (g_str_hash, g_str_equal, g_free,
	                                          (GDestroyNotify) g_ptr_array_unref);
	guint32 i = 0;

	while (i < length) {
		while (i < length && payload[i] != '<')
			i++;
		if (i >= length)
			break;

		guint32 start = ++i;
		while (i < length && payload[i] != ':' && payload[i] != '>')
			i++;
		if (i >= length || payload[i] != ':')
			continue;

		gchar *key = g_strndup ((const gchar *) payload + start, i - start);
		guint32 value_start = ++i;
		while (i < length && payload[i] != '>')
			i++;
		if (i >= length) {
			g_free (key);
			break;
		}
		gchar *value = g_strndup ((const gchar *) payload + value_start, i - value_start);
		i++;   /* '>' */

		GPtrArray *values = g_hash_table_lookup (meta, key);
		if (values == NULL) {
			values = g_ptr_array_new_with_free_func (g_free);
			g_hash_table_insert (meta, key, values);
			g_ptr_array_add (values, value);
		} else {
			g_ptr_array_add (values, value);
			g_free (key);
		}
	}

	return meta;
}

static const gchar *
meta_first (GHashTable *meta, const gchar *key)
{
	GPtrArray *values = g_hash_table_lookup (meta, key);

	return (values != NULL && values->len > 0) ? g_ptr_array_index (values, 0) : NULL;
}

static guint32
meta_address (GHashTable *meta, const gchar *key)
{
	const gchar *value = meta_first (meta, key);

	return value ? (guint32) g_ascii_strtoull (value, NULL, 10) : 0;
}

static void
sn_layer_free (SnLayer *layer)
{
	if (layer == NULL)
		return;
	g_free (layer->name);
	g_free (layer->protocol);
	g_free (layer->kind);
	g_free (layer);
}

static void
sn_page_free (SnPage *page)
{
	if (page == NULL)
		return;
	g_free (page->style);
	g_free (page->layer_seq);
	g_free (page->orientation);
	g_clear_pointer (&page->layers, g_ptr_array_unref);
	g_free (page);
}

static void
sn_doc_free (SnDoc *doc)
{
	if (doc == NULL)
		return;
	if (doc->pages != NULL) {
		for (gint i = 0; i <= doc->max_page; i++)
			sn_page_free (doc->pages[i]);
		g_free (doc->pages);
	}
	g_clear_pointer (&doc->annotations, json_node_unref);
	g_free (doc->type);
	g_clear_pointer (&doc->bytes, g_bytes_unref);
	g_free (doc);
}

/* ---- container parsing --------------------------------------------------- */

static SnDoc *
sn_doc_parse (const gchar *path, GError **error)
{
	g_autofree gchar *contents = NULL;
	gsize len = 0;

	if (!g_file_get_contents (path, &contents, &len, error))
		return NULL;
	if (len < 64 || (memcmp (contents, "note", 4) != 0 && memcmp (contents, "mark", 4) != 0)) {
		g_set_error (error, PPS_DOCUMENT_ERROR, PPS_DOCUMENT_ERROR_INVALID,
		             "%s is not a Supernote .note/.mark file", path);
		return NULL;
	}

	SnDoc *doc = g_new0 (SnDoc, 1);
	doc->bytes = g_bytes_new_take (g_steal_pointer (&contents), len);
	doc->data = g_bytes_get_data (doc->bytes, &doc->len);
	doc->type = g_strndup ((const gchar *) doc->data, 4);
	doc->version = atoi ((const gchar *) doc->data + 16);   /* SN_FILE_VER_XXXXXXXX */

	guint32 footer_addr = rd_u32 (doc->data + doc->len - 4);
	const guint8 *payload = NULL;
	guint32 length = 0;
	if (!sn_block (doc, footer_addr, &payload, &length)) {
		g_set_error (error, PPS_DOCUMENT_ERROR, PPS_DOCUMENT_ERROR_INVALID,
		             "Supernote footer block is missing in %s", path);
		sn_doc_free (doc);
		return NULL;
	}

	g_autoptr(GHashTable) footer = sn_meta_parse (payload, length);

	doc->width = 1404;
	doc->height = 1872;
	if (sn_block (doc, meta_address (footer, "FILE_FEATURE"), &payload, &length)) {
		g_autoptr(GHashTable) header = sn_meta_parse (payload, length);
		if (g_strcmp0 (meta_first (header, "APPLY_EQUIPMENT"), "N5") == 0) {
			doc->width = 1920;
			doc->height = 2560;
		}

		guint32 hl_addr = meta_address (header, "HIGHLIGHTINFO");
		if (hl_addr != 0 && sn_block (doc, hl_addr, &payload, &length)) {
			gsize decoded_len = 0;
			guchar *decoded = g_base64_decode ((const gchar *) payload, &decoded_len);
			if (decoded != NULL) {
				g_autoptr(JsonParser) parser = json_parser_new ();
				if (json_parser_load_from_data (parser, (const gchar *) decoded,
				                                (gssize) decoded_len, NULL)) {
					doc->annotations = json_node_ref (json_parser_get_root (parser));
					doc->has_highlights = TRUE;
				}
				g_free (decoded);
			}
		}
	}

	/* page blocks: PAGE1, PAGE2, ... (a .mark may skip numbers) */
	g_autoptr(GArray) numbers = g_array_new (FALSE, FALSE, sizeof (gint));
	GHashTableIter iter;
	gpointer key;
	g_hash_table_iter_init (&iter, footer);
	while (g_hash_table_iter_next (&iter, &key, NULL)) {
		const gchar *name = key;
		if (!g_str_has_prefix (name, "PAGE"))
			continue;
		const gchar *digits = name + 4;
		if (*digits == '\0')
			continue;
		gboolean all_digits = TRUE;
		for (const gchar *p = digits; *p; p++) {
			if (!g_ascii_isdigit (*p)) {
				all_digits = FALSE;
				break;
			}
		}
		if (all_digits) {
			gint number = atoi (digits);
			g_array_append_val (numbers, number);
		}
	}

	gint max_page = 0;
	for (guint i = 0; i < numbers->len; i++)
		max_page = MAX (max_page, g_array_index (numbers, gint, i));
	doc->max_page = max_page;
	doc->pages = g_new0 (SnPage *, max_page + 1);

	for (guint i = 0; i < numbers->len; i++) {
		gint number = g_array_index (numbers, gint, i);
		g_autofree gchar *key_name = g_strdup_printf ("PAGE%d", number);
		if (!sn_block (doc, meta_address (footer, key_name), &payload, &length))
			continue;

		g_autoptr(GHashTable) page_meta = sn_meta_parse (payload, length);
		SnPage *page = g_new0 (SnPage, 1);
		page->number = number;
		page->style = g_strdup (meta_first (page_meta, "PAGESTYLE"));
		page->layer_seq = g_strdup (meta_first (page_meta, "LAYERSEQ"));
		page->orientation = g_strdup (meta_first (page_meta, "ORIENTATION"));
		page->layers = g_ptr_array_new_with_free_func ((GDestroyNotify) sn_layer_free);

		static const gchar *layer_names[] = { "MAINLAYER", "LAYER1", "LAYER2",
		                                      "LAYER3", "BGLAYER" };
		for (gsize l = 0; l < G_N_ELEMENTS (layer_names); l++) {
			const guint8 *layer_payload = NULL;
			guint32 layer_length = 0;
			guint32 layer_addr = meta_address (page_meta, layer_names[l]);
			if (layer_addr == 0 ||
			    !sn_block (doc, layer_addr, &layer_payload, &layer_length))
				continue;

			g_autoptr(GHashTable) layer_meta = sn_meta_parse (layer_payload, layer_length);
			SnLayer *layer = g_new0 (SnLayer, 1);
			const gchar *name = meta_first (layer_meta, "LAYERNAME");
			layer->name = g_strdup (name ? name : layer_names[l]);
			layer->protocol = g_strdup (meta_first (layer_meta, "LAYERPROTOCOL"));
			layer->kind = g_strdup (meta_first (layer_meta, "LAYERTYPE"));
			guint32 bitmap_len = 0;
			if (sn_block (doc, meta_address (layer_meta, "LAYERBITMAP"),
			              &layer->bitmap, &bitmap_len))
				layer->bitmap_len = bitmap_len;
			else
				layer->bitmap = NULL;
			g_ptr_array_add (page->layers, layer);
		}

		doc->pages[number] = page;
		doc->n_pages++;
	}

	if (doc->n_pages == 0) {
		g_set_error (error, PPS_DOCUMENT_ERROR, PPS_DOCUMENT_ERROR_INVALID,
		             "Supernote file %s has no page blocks", path);
		sn_doc_free (doc);
		return NULL;
	}

	return doc;
}

static SnPage *
sn_page (SnDoc *doc, gint number)
{
	if (number < 1 || number > doc->max_page)
		return NULL;

	return doc->pages[number];
}

static SnLayer *
sn_layer_by_name (SnPage *page, const gchar *name)
{
	if (page == NULL)
		return NULL;
	for (guint i = 0; i < page->layers->len; i++) {
		SnLayer *layer = g_ptr_array_index (page->layers, i);
		if (g_strcmp0 (layer->name, name) == 0)
			return layer;
	}

	return NULL;
}

/* ---- RATTA_RLE decoder --------------------------------------------------- */

static void
sn_build_lut (guint8 lut[256], gboolean x2)
{
	for (gint i = 0; i < 256; i++)
		lut[i] = (guint8) i;      /* unknown code -> literal grey level */
	lut[0x61] = 0x00;                 /* black */
	lut[0x62] = SN_TRANSPARENT;       /* background */
	lut[0x65] = 0xFE;                 /* white */
	lut[0x66] = 0x00;                 /* marker black */
	lut[0x9D] = 0x9D;
	lut[0xC9] = 0xC9;
	lut[0x9E] = 0x9D;
	lut[0xCA] = 0xC9;
	if (x2) {
		lut[0x63] = 0x30;
		lut[0x64] = 0x50;
	} else {
		lut[0x63] = 0x9D;
		lut[0x64] = 0xC9;
	}
}

/* Decode one bitmap into `out` (w*h greys, SN_TRANSPARENT = empty). */
static void
sn_decode_rle (const guint8 *src, gsize n, gint width, gint height,
               const guint8 lut[256], gboolean all_blank, guint8 *out)
{
	gsize expected = (gsize) width * height;
	gsize pos = 0;
	guint32 held_code = 0, held_len = 0;
	gboolean hold = FALSE;

	memset (out, SN_TRANSPARENT, expected);

#define EMIT(code_value, run_length)                                                    \
	do {                                                                            \
		gsize run_ = (gsize) (run_length);                                      \
		if (pos + run_ > expected)                                              \
			run_ = expected - pos;                                          \
		memset (out + pos, lut[(code_value)], run_);                            \
		pos += run_;                                                            \
	} while (0)

	for (gsize i = 0; i + 1 < n; i += 2) {
		guint32 code = src[i];
		guint32 length = src[i + 1];

		if (hold) {
			hold = FALSE;
			if (code == held_code) {
				length = 1 + length + (((held_len & 0x7f) + 1) << 7);
				EMIT (code, length);
				continue;
			}
			EMIT (held_code, ((held_len & 0x7f) + 1) << 7);
		}

		if (length == 0xFF) {
			EMIT (code, all_blank ? 0x400 : 0x4000);
		} else if (length & 0x80) {
			held_code = code;
			held_len = length;
			hold = TRUE;
		} else {
			EMIT (code, length + 1);
		}
	}

	if (hold) {   /* tail run: largest shift that still fits */
		gsize gap = expected - pos;
		for (gint shift = 7; shift >= 0; shift--) {
			gsize run = ((held_len & 0x7f) + 1) << shift;
			if (run <= gap) {
				EMIT (held_code, run);
				break;
			}
		}
	}
#undef EMIT
}

static gboolean
sn_page_horizontal (SnPage *page)
{
	return g_strcmp0 (page->orientation, "1090") == 0 ||
	       g_strcmp0 (page->orientation, "1270") == 0;
}

/* Decode a layer into `out` (device-sized); handles horizontal pages. */
static gboolean
sn_decode_layer (SnDoc *doc, SnPage *page, SnLayer *layer, guint8 *out)
{
	if (layer == NULL || layer->bitmap == NULL)
		return FALSE;

	guint8 lut[256];
	sn_build_lut (lut, doc->version >= 20230015);

	gboolean blank = g_strcmp0 (layer->name, "BGLAYER") == 0 &&
	                 g_strcmp0 (page->style, "style_white") == 0;

	if (!sn_page_horizontal (page)) {
		sn_decode_rle (layer->bitmap, layer->bitmap_len, doc->width, doc->height,
		               lut, blank, out);
		return TRUE;
	}

	/* horizontal pages: the bitmap is stored transposed */
	guint8 *tmp = g_malloc_n ((gsize) doc->width * doc->height, 1);
	sn_decode_rle (layer->bitmap, layer->bitmap_len, doc->height, doc->width,
	               lut, blank, tmp);
	for (gint y = 0; y < doc->height; y++)
		for (gint x = 0; x < doc->width; x++)
			out[(gsize) y * doc->width + x] =
			    tmp[(gsize) x * doc->height + y];
	g_free (tmp);

	return TRUE;
}

/* ---- highlight geometry --------------------------------------------------- */

typedef struct {
	gdouble scale;      /* device px per PDF point */
	gdouble dx, dy;     /* device px offset of PDF origin */
	gboolean valid;
} SnTransform;

static JsonArray *
sn_page_annotations (SnDoc *doc, gint pdf_page_index)
{
	if (!doc->has_highlights || doc->annotations == NULL ||
	    !JSON_NODE_HOLDS_OBJECT (doc->annotations))
		return NULL;

	JsonObject *all = json_node_get_object (doc->annotations);
	g_autofree gchar *key = g_strdup_printf ("%d", pdf_page_index);
	JsonNode *node = json_object_get_member (all, key);

	if (node == NULL || !JSON_NODE_HOLDS_ARRAY (node))
		return NULL;

	return json_node_get_array (node);
}

static gdouble
json_double (JsonObject *object, const gchar *member, gdouble fallback)
{
	return json_object_has_member (object, member)
	           ? json_object_get_double_member (object, member)
	           : fallback;
}

/* Fit device_px = scale*pdf_pt + offset from the paired highlight rectangles. */
static SnTransform
sn_page_transform (SnDoc *doc, gint pdf_page_index, gdouble pdf_w, gdouble pdf_h)
{
	SnTransform transform = { 0, 0, 0, FALSE };
	JsonArray *annotations = sn_page_annotations (doc, pdf_page_index);

	gdouble n = 0, sx = 0, sy = 0, sxx = 0, sxy = 0;
	gdouble sy2 = 0, syy = 0, syy2 = 0, syy3 = 0;
	gdouble cx = 0, cy = 0;

	if (annotations != NULL) {
		for (guint a = 0; a < json_array_get_length (annotations); a++) {
			JsonObject *annotation = json_array_get_object_element (annotations, a);
			if (annotation == NULL)
				continue;
			JsonArray *pdf_rects = json_object_get_array_member (annotation, "mupdfRectList");
			JsonArray *dev_rects = json_object_get_array_member (annotation, "rnRectList");
			if (pdf_rects == NULL || dev_rects == NULL ||
			    json_array_get_length (pdf_rects) != json_array_get_length (dev_rects))
				continue;

			for (guint r = 0; r < json_array_get_length (pdf_rects); r++) {
				JsonObject *pdf_rect = json_array_get_object_element (pdf_rects, r);
				JsonObject *dev_rect = json_array_get_object_element (dev_rects, r);
				if (pdf_rect == NULL || dev_rect == NULL)
					continue;

				const gdouble px[2] = { json_double (pdf_rect, "x0", 0),
				                        json_double (pdf_rect, "x1", 0) };
				const gdouble py[2] = { json_double (pdf_rect, "y0", 0),
				                        json_double (pdf_rect, "y1", 0) };
				const gdouble dxv[2] = { json_double (dev_rect, "left", 0),
				                         json_double (dev_rect, "right", 0) };
				const gdouble dyv[2] = { json_double (dev_rect, "top", 0),
				                         json_double (dev_rect, "bottom", 0) };

				for (gint i = 0; i < 2; i++) {
					n += 1;
					sx += px[i]; sy += dxv[i];
					sxx += px[i] * px[i]; sxy += px[i] * dxv[i];
					sy2 += py[i]; syy += dyv[i];
					syy2 += py[i] * py[i]; syy3 += py[i] * dyv[i];
					cx += dxv[i]; cy += dyv[i];
				}
			}
		}
	}

	gdouble denom_x = n * sxx - sx * sx;
	gdouble denom_y = n * syy2 - sy2 * sy2;
	if (n >= 2 && fabs (denom_x) > 1e-9 && fabs (denom_y) > 1e-9) {
		gdouble slope_x = (n * sxy - sx * cx) / denom_x;
		gdouble slope_y = (n * syy3 - sy2 * cy) / denom_y;
		gdouble scale = (slope_x + slope_y) / 2.0;
		if (scale > 0) {
			transform.scale = scale;
			transform.dx = (cx - slope_x * sx) / n;
			transform.dy = (cy - slope_y * sy2) / n;
			transform.valid = TRUE;
			return transform;
		}
	}

	if (pdf_w > 0 && pdf_h > 0) {   /* fallback: fit width, centre vertically */
		gdouble scale = doc->width / pdf_w;
		transform.scale = scale;
		transform.dx = 0;
		transform.dy = (doc->height - pdf_h * scale) / 2.0;
		transform.valid = TRUE;
	}

	return transform;
}

/* ---- rendering ------------------------------------------------------------ */

static inline guint32
grey_argb (guint8 grey)
{
	return 0xFF000000u | ((guint32) grey << 16) | ((guint32) grey << 8) | grey;
}

/* Draw a device-space grey plane into `cr`, scaled by f. */
static void
paint_grey_plane (cairo_t *cr, const guint8 *plane, gint dw, gint dh, gdouble f)
{
	guint32 *buf = g_malloc_n ((gsize) dw * dh, sizeof (guint32));
	for (gsize i = 0; i < (gsize) dw * dh; i++) {
		guint8 grey = plane[i];
		buf[i] = grey_argb (grey == SN_TRANSPARENT ? 0xFF : grey);
	}

	cairo_surface_t *surface = cairo_image_surface_create_for_data (
	    (guchar *) buf, CAIRO_FORMAT_ARGB32, dw, dh, dw * 4);
	cairo_surface_mark_dirty (surface);

	cairo_save (cr);
	cairo_scale (cr, f, f);
	cairo_set_source_surface (cr, surface, 0, 0);
	cairo_pattern_set_filter (cairo_get_source (cr), CAIRO_FILTER_GOOD);
	cairo_paint (cr);
	cairo_restore (cr);

	cairo_surface_destroy (surface);
	g_free (buf);
}

/* Draw a device-space ink plane as a transparent overlay, scaled by f. */
static void
paint_ink_plane (cairo_t *cr, const guint8 *plane, gint dw, gint dh, gdouble f)
{
	guint32 *buf = g_malloc_n ((gsize) dw * dh, sizeof (guint32));
	for (gsize i = 0; i < (gsize) dw * dh; i++) {
		guint8 grey = plane[i];
		buf[i] = grey == SN_TRANSPARENT ? 0u : grey_argb (grey);
	}

	cairo_surface_t *surface = cairo_image_surface_create_for_data (
	    (guchar *) buf, CAIRO_FORMAT_ARGB32, dw, dh, dw * 4);
	cairo_surface_mark_dirty (surface);

	cairo_save (cr);
	cairo_scale (cr, f, f);
	cairo_set_source_surface (cr, surface, 0, 0);
	cairo_pattern_set_filter (cairo_get_source (cr), CAIRO_FILTER_GOOD);
	cairo_paint (cr);
	cairo_restore (cr);

	cairo_surface_destroy (surface);
	g_free (buf);
}

static void
paint_highlights (cairo_t *cr, SnDoc *doc, gint pdf_page_index,
                  SnTransform transform, gdouble f)
{
	JsonArray *annotations = sn_page_annotations (doc, pdf_page_index);
	if (annotations == NULL || !transform.valid)
		return;

	for (guint a = 0; a < json_array_get_length (annotations); a++) {
		JsonObject *annotation = json_array_get_object_element (annotations, a);
		if (annotation == NULL)
			continue;
		JsonArray *rects = json_object_get_array_member (annotation, "mupdfRectList");
		if (rects == NULL)
			continue;

		gint type = json_object_has_member (annotation, "annotationType")
		                ? json_object_get_int_member (annotation, "annotationType")
		                : 0;
		gint colour = json_object_has_member (annotation, "colorType")
		                  ? json_object_get_int_member (annotation, "colorType")
		                  : 0;
		if (colour < 0 || colour >= (gint) G_N_ELEMENTS (SN_HL_COLORS))
			colour = 0;
		const guint8 *tint = SN_HL_COLORS[colour];

		for (guint r = 0; r < json_array_get_length (rects); r++) {
			JsonObject *rect = json_array_get_object_element (rects, r);
			if (rect == NULL)
				continue;

			gdouble x0 = (json_double (rect, "x0", 0) * transform.scale + transform.dx) * f;
			gdouble x1 = (json_double (rect, "x1", 0) * transform.scale + transform.dx) * f;
			gdouble y0 = (json_double (rect, "y0", 0) * transform.scale + transform.dy) * f;
			gdouble y1 = (json_double (rect, "y1", 0) * transform.scale + transform.dy) * f;
			if (x1 <= x0 || y1 <= y0)
				continue;

			if (type == 1 || type == 2) {   /* underline / strikethrough */
				gdouble band = MAX (2.0, (y1 - y0) / 8.0);
				if (type == 1)
					y0 = y1 - band;
				else
					y1 = y0 + band;
				cairo_set_source_rgba (cr, tint[0] / 255.0, tint[1] / 255.0,
				                       tint[2] / 255.0, 0.75);
			} else {
				cairo_set_source_rgba (cr, tint[0] / 255.0, tint[1] / 255.0,
				                       tint[2] / 255.0, SN_HL_ALPHA);
			}
			cairo_rectangle (cr, x0, y0, x1 - x0, y1 - y0);
			cairo_fill (cr);
		}
	}
}

/* ---- the document --------------------------------------------------------- */

#define SN_TYPE_DOCUMENT (sn_document_get_type ())

G_DECLARE_FINAL_TYPE (SnDocument, sn_document, SN, DOCUMENT, PpsDocument)

struct _SnDocument {
	PpsDocument parent_instance;

	gchar *path;                  /* the .note / .mark */
	gchar *pdf_path;              /* sibling PDF of a .mark, or NULL */
	SnDoc *doc;

	PpsDocument *pdf_document;    /* lazy, via Papers' own PDF backend */
	gint pdf_pages;
};

G_DEFINE_TYPE (SnDocument, sn_document, PPS_TYPE_DOCUMENT)

/* Papers' PDF backend module, looked up next to this one. */
static GModule *
sn_pdf_module (void)
{
	static GModule *module = NULL;
	static gboolean tried = FALSE;

	if (tried)
		return module;
	tried = TRUE;

	g_autofree gchar *near = NULL;
	Dl_info info;
	if (dladdr ((void *) pps_backend_query_type, &info) != 0 && info.dli_fname != NULL) {
		g_autofree gchar *dir = g_path_get_dirname (info.dli_fname);
		near = g_build_filename (dir, "libpdfdocument.so", NULL);
	}

	const gchar *candidates[] = {
		near,
		"/usr/lib/x86_64-linux-gnu/papers/6/backends/libpdfdocument.so",
		"/usr/lib/aarch64-linux-gnu/papers/6/backends/libpdfdocument.so",
		"/usr/lib/x86_64-linux-gnu/papers/7/backends/libpdfdocument.so",
		NULL,
	};

	for (gint i = 0; candidates[i] != NULL; i++) {
		if (g_file_test (candidates[i], G_FILE_TEST_EXISTS)) {
			module = g_module_open (candidates[i], 0);
			if (module != NULL) {
				g_module_make_resident (module);
				break;
			}
		}
	}

	return module;
}

static PpsDocument *
sn_pdf_document (SnDocument *self)
{
	if (self->pdf_document != NULL || self->pdf_path == NULL)
		return self->pdf_document;

	GModule *module = sn_pdf_module ();
	if (module == NULL)
		return NULL;

	typedef GType (*QueryTypeFunc) (void);
	QueryTypeFunc query_type = NULL;
	if (!g_module_symbol (module, "pps_backend_query_type", (gpointer *) &query_type))
		return NULL;

	GType type = query_type ();
	if (!g_type_is_a (type, PPS_TYPE_DOCUMENT))
		return NULL;

	PpsDocument *document = g_object_new (type, NULL);
	g_autofree gchar *uri = g_filename_to_uri (self->pdf_path, NULL, NULL);
	GError *error = NULL;
	if (!pps_document_load (document, uri, &error)) {
		g_clear_error (&error);
		g_object_unref (document);
		return NULL;
	}
	pps_document_setup_cache (document);

	self->pdf_document = document;
	self->pdf_pages = pps_document_get_n_pages (document);

	return document;
}

static void
sn_document_reset_pdf (SnDocument *self)
{
	g_clear_pointer (&self->pdf_document, g_object_unref);
	self->pdf_pages = 0;
	g_clear_pointer (&self->pdf_path, g_free);
}

static gboolean
sn_document_load (PpsDocument *document, const char *uri, GError **error)
{
	SnDocument *self = SN_DOCUMENT (document);
	g_autofree gchar *path = NULL;

	if (uri == NULL) {
		g_set_error_literal (error, PPS_DOCUMENT_ERROR, PPS_DOCUMENT_ERROR_INVALID,
		                     "No document URI given");
		return FALSE;
	}
	if (g_str_has_prefix (uri, "file://"))
		path = g_filename_from_uri (uri, NULL, error);
	else
		path = g_strdup (uri);
	if (path == NULL)
		return FALSE;

	if (g_getenv ("SN_DEBUG"))
		g_printerr ("sn: load path=%s\n", path);

	SnDoc *doc = sn_doc_parse (path, error);
	if (doc == NULL) {
		if (g_getenv ("SN_DEBUG"))
			g_printerr ("sn: parse failed: %s\n",
			            (error && *error) ? (*error)->message : "(no error set)");
		return FALSE;
	}
	if (g_getenv ("SN_DEBUG"))
		g_printerr ("sn: parsed type=%s pages=%d max=%d size=%dx%d\n", doc->type,
		            doc->n_pages, doc->max_page, doc->width, doc->height);

	g_clear_pointer (&self->doc, sn_doc_free);
	sn_document_reset_pdf (self);
	self->doc = doc;
	g_free (self->path);
	self->path = g_steal_pointer (&path);

	if (g_strcmp0 (doc->type, "mark") == 0) {
		g_autofree gchar *stem = g_strndup (self->path, strlen (self->path) - 5);
		if (g_file_test (stem, G_FILE_TEST_EXISTS))
			self->pdf_path = g_strdup (stem);
	}

	return TRUE;
}

static gint
sn_document_get_n_pages (PpsDocument *document)
{
	SnDocument *self = SN_DOCUMENT (document);
	if (self->doc == NULL)
		return 0;

	if (self->pdf_path != NULL) {
		sn_pdf_document (self);
		if (self->pdf_pages > 0)
			return self->pdf_pages;
	}

	return g_strcmp0 (self->doc->type, "mark") == 0 ? self->doc->max_page
	                                                : self->doc->n_pages;
}

static void
sn_document_get_page_size (PpsDocument *document, PpsPage *page,
                           double *width, double *height)
{
	SnDocument *self = SN_DOCUMENT (document);

	if (self->doc == NULL) {
		*width = *height = 0;
		return;
	}

	/* the device page the tablet showed; margins included for a .mark */
	*width = self->doc->width * 72.0 / SN_DPI;
	*height = self->doc->height * 72.0 / SN_DPI;
}

static gchar *
sn_document_get_page_label (PpsDocument *document, PpsPage *page)
{
	return g_strdup_printf ("%d", (page ? page->index : 0) + 1);
}

static cairo_surface_t *
sn_rotate (cairo_surface_t *src, gint rotation)
{
	gint w = cairo_image_surface_get_width (src);
	gint h = cairo_image_surface_get_height (src);
	gint rw, rh;
	cairo_surface_t *dst;
	cairo_t *cr;

	rotation = ((rotation % 360) + 360) % 360;
	if (rotation == 0)
		return src;

	rw = (rotation == 180) ? w : h;
	rh = (rotation == 180) ? h : w;

	dst = cairo_image_surface_create (CAIRO_FORMAT_ARGB32, rw, rh);
	cr = cairo_create (dst);
	if (rotation == 90) {
		cairo_translate (cr, rw, 0);
		cairo_rotate (cr, G_PI / 2.0);
	} else if (rotation == 180) {
		cairo_translate (cr, rw, rh);
		cairo_rotate (cr, G_PI);
	} else {
		cairo_translate (cr, 0, rh);
		cairo_rotate (cr, -G_PI / 2.0);
	}
	cairo_set_source_surface (cr, src, 0, 0);
	cairo_paint (cr);
	cairo_destroy (cr);
	cairo_surface_destroy (src);

	return dst;
}

static cairo_surface_t *
sn_render_note (SnDocument *self, gint page_index, gint out_w)
{
	SnDoc *doc = self->doc;
	SnPage *page = sn_page (doc, page_index + 1);
	if (page == NULL)
		return NULL;

	gint dw = doc->width, dh = doc->height;
	gdouble f = (gdouble) out_w / dw;
	gint out_h = MAX (1, (gint) (dh * f + 0.5));

	cairo_surface_t *target = cairo_image_surface_create (CAIRO_FORMAT_ARGB32, out_w, out_h);
	cairo_t *cr = cairo_create (target);
	cairo_set_source_rgb (cr, 1, 1, 1);
	cairo_paint (cr);

	g_autofree gchar **order = g_strsplit (page->layer_seq ? page->layer_seq : "", ",", -1);
	guint8 *plane = g_malloc_n ((gsize) dw * dh, 1);

	/* bottom-most layer first: reversed LAYERSEQ */
	for (gint i = (gint) g_strv_length (order) - 1; i >= 0; i--) {
		const gchar *name = order[i];
		if (name == NULL || *name == '\0')
			continue;
		SnLayer *layer = sn_layer_by_name (page, name);
		if (layer == NULL)
			continue;
		if (!sn_decode_layer (doc, page, layer, plane))
			continue;
		/* transparent pixels must let the layer below through (e.g. the ruled
		 * template under the ink), so composite with alpha rather than painting
		 * a white rectangle over the page */
		paint_ink_plane (cr, plane, dw, dh, f);
	}

	g_free (plane);
	cairo_destroy (cr);

	return target;
}

static cairo_surface_t *
sn_render_mark (SnDocument *self, gint pdf_page_index, gint out_w)
{
	SnDoc *doc = self->doc;
	gint dw = doc->width, dh = doc->height;
	gdouble f = (gdouble) out_w / dw;
	gint out_h = MAX (1, (gint) (dh * f + 0.5));

	cairo_surface_t *target = cairo_image_surface_create (CAIRO_FORMAT_ARGB32, out_w, out_h);
	cairo_t *cr = cairo_create (target);
	cairo_set_source_rgb (cr, 1, 1, 1);
	cairo_paint (cr);

	/* geometry: PDF points -> device pixels, recovered from the highlights */
	gdouble pdf_w = 0, pdf_h = 0;
	PpsDocument *pdf = self->pdf_path ? sn_pdf_document (self) : NULL;
	if (pdf != NULL && pdf_page_index < self->pdf_pages)
		pps_document_get_page_size (pdf, pdf_page_index, &pdf_w, &pdf_h);

	SnTransform transform = sn_page_transform (doc, pdf_page_index, pdf_w, pdf_h);

	/* 1. the PDF page, rasterised by Papers' own PDF backend.  The raster is
	 *    sized to a whole pixel width and placed on integer coordinates so the
	 *    text lands where the tablet showed it (and where snformat.py puts it). */
	if (pdf != NULL && pdf_page_index < self->pdf_pages && transform.valid && pdf_w > 0) {
		PpsPage *pdf_page = pps_document_get_page (pdf, pdf_page_index);
		if (pdf_page != NULL) {
			gint pdf_px = MAX (1, (gint) (pdf_w * transform.scale * f + 0.5));
			gdouble render_scale = pdf_px / pdf_w;
			PpsRenderContext *rc = pps_render_context_new (
			    pdf_page, 0, render_scale, PPS_RENDER_ANNOTS_NONE);
			cairo_surface_t *pdf_surface = pps_document_render (pdf, rc);
			if (pdf_surface != NULL) {
				cairo_save (cr);
				cairo_set_source_surface (cr, pdf_surface,
				                          round (transform.dx * f),
				                          round (transform.dy * f));
				cairo_paint (cr);
				cairo_restore (cr);
				cairo_surface_destroy (pdf_surface);
			}
			g_object_unref (rc);
			g_object_unref (pdf_page);
		}
	}

	/* 2. highlights, under the ink like on the tablet */
	paint_highlights (cr, doc, pdf_page_index, transform, f);

	/* 3. ink: only the pages that hold any (a .mark skips empty ones) */
	SnPage *page = sn_page (doc, pdf_page_index + 1);
	if (page != NULL) {
		guint8 *plane = g_malloc_n ((gsize) dw * dh, 1);
		memset (plane, SN_TRANSPARENT, (gsize) dw * dh);
		for (guint i = 0; i < page->layers->len; i++) {
			SnLayer *layer = g_ptr_array_index (page->layers, i);
			if (g_strcmp0 (layer->name, "BGLAYER") == 0)
				continue;
			sn_decode_layer (doc, page, layer, plane);
		}
		paint_ink_plane (cr, plane, dw, dh, f);
		g_free (plane);
	}

	cairo_destroy (cr);

	return target;
}

static cairo_surface_t *
sn_document_render (PpsDocument *document, PpsRenderContext *rc)
{
	SnDocument *self = SN_DOCUMENT (document);
	if (self->doc == NULL || rc == NULL || rc->page == NULL)
		return NULL;

	gint page_index = rc->page->index;
	gdouble scale = rc->scale > 0 ? rc->scale : 1.0;
	gint out_w = MAX (1, (gint) (self->doc->width * 72.0 / SN_DPI * scale + 0.5));

	cairo_surface_t *surface = g_strcmp0 (self->doc->type, "note") == 0
	                               ? sn_render_note (self, page_index, out_w)
	                               : sn_render_mark (self, page_index, out_w);

	if (surface != NULL && rc->rotation != 0)
		surface = sn_rotate (surface, rc->rotation);

	return surface;
}

/* cairo ARGB32 surface -> GdkPixbuf (RGB), without depending on GTK. */
static GdkPixbuf *
sn_pixbuf_from_surface (cairo_surface_t *surface)
{
	gint w = cairo_image_surface_get_width (surface);
	gint h = cairo_image_surface_get_height (surface);
	gint stride = cairo_image_surface_get_stride (surface);
	const guint8 *data = cairo_image_surface_get_data (surface);
	GdkPixbuf *pixbuf = gdk_pixbuf_new (GDK_COLORSPACE_RGB, FALSE, 8, w, h);
	guchar *dst = gdk_pixbuf_get_pixels (pixbuf);
	gint dst_stride = gdk_pixbuf_get_rowstride (pixbuf);

	cairo_surface_flush (surface);

	for (gint y = 0; y < h; y++) {
		const guint32 *src = (const guint32 *) (data + y * stride);
		guchar *row = dst + y * dst_stride;
		for (gint x = 0; x < w; x++) {
			guint32 pixel = src[x];
			row[x * 3 + 0] = (pixel >> 16) & 0xff;
			row[x * 3 + 1] = (pixel >> 8) & 0xff;
			row[x * 3 + 2] = pixel & 0xff;
		}
	}

	return pixbuf;
}

static GdkPixbuf *
sn_document_get_thumbnail (PpsDocument *document, PpsRenderContext *rc)
{
	cairo_surface_t *surface = sn_document_render (document, rc);
	if (surface == NULL)
		return NULL;

	GdkPixbuf *pixbuf = sn_pixbuf_from_surface (surface);
	cairo_surface_destroy (surface);

	return pixbuf;
}

static PpsDocumentInfo *
sn_document_get_info (PpsDocument *document)
{
	SnDocument *self = SN_DOCUMENT (document);
	PpsDocumentInfo *info = pps_document_info_new ();
	gboolean mark = self->doc != NULL && g_strcmp0 (self->doc->type, "mark") == 0;

	info->format = g_strdup (mark ? "Supernote annotation layer"
	                              : "Supernote notebook");
	info->n_pages = self->doc == NULL
	                    ? 0
	                    : (mark ? MAX (self->doc->max_page, self->pdf_pages)
	                            : self->doc->n_pages);
	info->fields_mask |= PPS_DOCUMENT_INFO_FORMAT | PPS_DOCUMENT_INFO_N_PAGES;

	return info;
}

static void
sn_document_finalize (GObject *object)
{
	SnDocument *self = SN_DOCUMENT (object);

	g_clear_pointer (&self->pdf_document, g_object_unref);
	g_clear_pointer (&self->doc, sn_doc_free);
	g_clear_pointer (&self->path, g_free);
	g_clear_pointer (&self->pdf_path, g_free);

	G_OBJECT_CLASS (sn_document_parent_class)->finalize (object);
}

static void
sn_document_class_init (SnDocumentClass *klass)
{
	GObjectClass *object_class = G_OBJECT_CLASS (klass);
	PpsDocumentClass *document_class = PPS_DOCUMENT_CLASS (klass);

	object_class->finalize = sn_document_finalize;

	document_class->load = sn_document_load;
	document_class->get_n_pages = sn_document_get_n_pages;
	document_class->get_page_size = sn_document_get_page_size;
	document_class->get_page_label = sn_document_get_page_label;
	document_class->render = sn_document_render;
	document_class->get_thumbnail = sn_document_get_thumbnail;
	document_class->get_info = sn_document_get_info;
}

static void
sn_document_init (SnDocument *self)
{
	self->path = NULL;
	self->pdf_path = NULL;
	self->doc = NULL;
	self->pdf_document = NULL;
	self->pdf_pages = 0;
}

G_MODULE_EXPORT GType
pps_backend_query_type (void)
{
	return SN_TYPE_DOCUMENT;
}
