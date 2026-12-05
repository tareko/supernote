/* probe.c — drive the Supernote backend through libppsdocument's public API.
 *
 * It does exactly the two steps Papers performs:
 *   1. g_module_open(<backends-dir>/sndocument) + pps_backend_query_type()  (the
 *      path/descriptor resolution itself is what Papers does; watched in strace)
 *   2. the PpsDocument vtable: load, get_n_pages, get_page_size, render,
 *      get_thumbnail, get_info
 *
 * Usage: papers-probe FILE OUT.png [scale]
 * Needs PPS_BACKENDS_DIR pointing at the directory with libsndocument.so.
 */
#define __PPS_PAPERS_DOCUMENT_H_INSIDE__
#define PAPERS_COMPILATION
#include <glib.h>
#include <gmodule.h>
#include <cairo.h>
#include <stdio.h>
#include "pps-document.h"

typedef GType (*QueryTypeFunc) (void);

int main (int argc, char **argv)
{
    const char *dir = g_getenv ("PPS_BACKENDS_DIR");
    if (argc < 3 || dir == NULL) {
        printf ("usage: PPS_BACKENDS_DIR=<dir> %s FILE OUT.png [scale]\n", argv[0]);
        return 2;
    }

    g_autofree gchar *module_path = g_build_filename (dir, "sndocument", NULL);
    GModule *module = g_module_open (module_path, 0);
    if (module == NULL) { printf ("MODULE LOAD FAILED: %s\n", g_module_error ()); return 1; }

    QueryTypeFunc query_type = NULL;
    if (!g_module_symbol (module, "pps_backend_query_type", (gpointer *) &query_type)) {
        printf ("SYMBOL MISSING: %s\n", g_module_error ());
        return 1;
    }
    GType type = query_type ();
    printf ("backend type : %s\n", g_type_name (type));
    if (!g_type_is_a (type, PPS_TYPE_DOCUMENT)) { printf ("WRONG TYPE\n"); return 1; }

    PpsDocument *document = g_object_new (type, NULL);
    g_autofree gchar *absolute = g_canonicalize_filename (argv[1], NULL);
    g_autofree gchar *uri = g_filename_to_uri (absolute, NULL, NULL);
    GError *error = NULL;
    if (!pps_document_load (document, uri, &error)) {
        printf ("LOAD FAILED: %s\n", error ? error->message : "unknown");
        return 1;
    }

    pps_document_setup_cache (document);   /* what Papers does right after load */

    int n_pages = pps_document_get_n_pages (document);
    double width = 0, height = 0;
    pps_document_get_page_size (document, 0, &width, &height);
    g_autofree gchar *label = pps_document_get_page_label (document, 0);
    printf ("opened       : %d pages, %.2f x %.2f pt, label '%s'\n", n_pages, width, height, label);

    PpsPage *page = pps_document_get_page (document, 0);
    double scale = argc > 3 ? g_ascii_strtod (argv[3], NULL) : 2.0;
    PpsRenderContext *rc = pps_render_context_new (page, 0, scale, PPS_RENDER_ANNOTS_NONE);
    cairo_surface_t *surface = pps_document_render (document, rc);
    if (surface == NULL) { printf ("RENDER FAILED\n"); return 1; }
    printf ("rendered     : %dx%d px at scale %.2f\n",
            cairo_image_surface_get_width (surface), cairo_image_surface_get_height (surface), scale);
    cairo_surface_write_to_png (surface, argv[2]);

    GdkPixbuf *thumb = pps_document_get_thumbnail (document, rc);
    printf ("thumbnail    : %dx%d px\n",
            thumb ? gdk_pixbuf_get_width (thumb) : 0, thumb ? gdk_pixbuf_get_height (thumb) : 0);

    /* every page + a thumbnail, with timings */
    gint64 t0 = g_get_monotonic_time ();
    gint rendered = 0;
    double worst = 0;
    for (int i = 0; i < n_pages; i++) {
        PpsPage *p = pps_document_get_page (document, i);
        PpsRenderContext *r = pps_render_context_new (p, 0, scale, PPS_RENDER_ANNOTS_NONE);
        gint64 t1 = g_get_monotonic_time ();
        cairo_surface_t *sf = pps_document_render (document, r);
        double ms = (g_get_monotonic_time () - t1) / 1000.0;
        if (sf == NULL) printf ("  page %d: RENDER FAILED\n", i + 1);
        else { rendered++; worst = MAX (worst, ms); cairo_surface_destroy (sf); }
        g_object_unref (r);
        g_object_unref (p);
    }
    printf ("all pages    : %d/%d rendered, worst %.0f ms, total %.0f ms\n",
            rendered, n_pages, worst, (g_get_monotonic_time () - t0) / 1000.0);

    PpsPage *p0 = pps_document_get_page (document, 0);
    PpsRenderContext *thumb_rc = pps_render_context_new (p0, 0, 0.3, PPS_RENDER_ANNOTS_NONE);
    GdkPixbuf *t2 = pps_document_get_thumbnail (document, thumb_rc);
    printf ("thumb @0.3   : %dx%d px\n", t2 ? gdk_pixbuf_get_width (t2) : 0,
            t2 ? gdk_pixbuf_get_height (t2) : 0);
    g_object_unref (thumb_rc);
    g_object_unref (p0);

    PpsDocumentInfo *info = pps_document_get_info (document);
    printf ("info         : format '%s', %d pages\n",
            info && info->format ? info->format : "?", info ? info->n_pages : 0);

    g_object_unref (page);
    g_object_unref (document);
    return 0;
}
