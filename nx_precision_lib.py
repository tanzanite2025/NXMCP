"""Backward-compatibility facade re-exporting split NXMCP modules cleanly.

New callers should prefer importing dxf_reader, nx_context, nx_read_tools, or nx_write_tools directly.
"""
import dxf_reader
import nx_context
import nx_drafting_tools
import nx_read_tools
import nx_surface_tools
import nx_write_tools

FACE_TYPE_MAP = nx_read_tools.FACE_TYPE_MAP

json_safe = nx_context.json_safe
read_dxf_curves = dxf_reader.read_dxf_curves

get_session_state = nx_read_tools.get_session_state
query_assembly = nx_read_tools.query_assembly
query_drawings = nx_read_tools.query_drawings
inspect_geometry = nx_read_tools.inspect_geometry
inspect_surface_quality = nx_read_tools.inspect_surface_quality
surface_and_shell_op = nx_surface_tools.surface_and_shell_op
batch_ops = nx_surface_tools.batch_ops
drafting_ops = nx_drafting_tools.drafting_ops

set_fine_display = nx_write_tools.set_fine_display
capture_view = nx_write_tools.capture_view
import_step_flat = nx_write_tools.import_step_flat
revolve_closed_profile_uf = nx_write_tools.revolve_closed_profile_uf
safe_save = nx_write_tools.safe_save
safe_save_as = nx_write_tools.safe_save_as
export_cad = nx_write_tools.export_cad

_collect_isolated_paths_and_keep_tags = nx_write_tools._collect_isolated_paths_and_keep_tags
