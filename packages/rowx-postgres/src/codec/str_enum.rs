use pyo3::prelude::*;
use pyo3::types::PyDictMethods;
use rowx_postgres::{Kind, Type};
use rowx_py_core::row::Members;

use crate::codec::text;
use crate::errors::decode_error;

/// The member of the column's `StrEnum` whose value is the label. The lookup is by the label text, so
/// a label added after the statement was prepared is found when the class has it.
///
/// # Errors
/// `DecodeError` when the column is not an enum, or no member has the label.
pub fn decode<'py>(
    py: Python<'py>,
    ty: &Type,
    raw: &[u8],
    members: &Members,
) -> PyResult<Bound<'py, PyAny>> {
    let name = &members.name;
    if !matches!(ty.kind(), Kind::Enum(_)) {
        return Err(decode_error(
            py,
            &format!(
                "`{name}` reads a PostgreSQL enum column, but the column type is {}; annotate `str`",
                ty.name()
            ),
        ));
    }
    let label = text::decode(py, ty, raw)?;
    match members.by_label.bind(py).get_item(&label)? {
        Some(member) => Ok(member),
        None => Err(decode_error(
            py,
            &format!(
                "`{name}` has no member for the label {} of the enum \"{}\"",
                label.repr()?,
                ty.name()
            ),
        )),
    }
}
