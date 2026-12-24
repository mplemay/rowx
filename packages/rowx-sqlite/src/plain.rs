// SQLite has no enum type, so a row type with a `StrEnum` is refused as the arguments are read
use pyo3::prelude::*;
use rowx_py_core::row::ColumnFlag;

use crate::named::RowShape;
use rowx_py_core::errors::interface_error;

fn refuse(py: Python<'_>, name: &str) -> PyErr {
    interface_error(
        py,
        &format!(
            "`{name}` is a `StrEnum`, which reads a PostgreSQL enum column, and SQLite has no enum type; annotate `str`"
        ),
    )
}

/// The flags of a column that is no `StrEnum`.
pub(crate) struct PlainFlag(pub(crate) ColumnFlag);

impl<'a, 'py> FromPyObject<'a, 'py> for PlainFlag {
    type Error = PyErr;

    fn extract(obj: Borrowed<'a, 'py, PyAny>) -> PyResult<Self> {
        let flag: ColumnFlag = obj.extract()?;
        match &flag.members {
            Some(members) => Err(refuse(obj.py(), &members.name)),
            None => Ok(Self(flag)),
        }
    }
}

pub(crate) fn plain(flags: Vec<PlainFlag>) -> Vec<ColumnFlag> {
    flags.into_iter().map(|flag| flag.0).collect()
}

/// A named row shape with no `StrEnum` field.
pub(crate) struct PlainShape(pub(crate) Py<RowShape>);

impl<'a, 'py> FromPyObject<'a, 'py> for PlainShape {
    type Error = PyErr;

    fn extract(obj: Borrowed<'a, 'py, PyAny>) -> PyResult<Self> {
        let shape: Py<RowShape> = obj.extract()?;
        if let Some(name) = shape.get().data().str_enum() {
            return Err(refuse(obj.py(), name));
        }
        Ok(Self(shape))
    }
}
