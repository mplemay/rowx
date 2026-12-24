pub mod array;
pub mod array_enc;
pub mod bits;
pub mod bytes;
pub mod exact;
pub mod extension;
pub mod extract;
pub mod float;
pub mod geometric;
pub mod int;
pub mod json;
pub mod mac;
pub mod money;
pub mod network;
pub mod numeric;
pub mod range;
pub mod str_enum;
pub mod temporal;
pub mod temporal_enc;
pub mod text;
pub mod uuid;

use pyo3::prelude::*;
use rowx_postgres::error::Error;
use rowx_postgres::exec::Param;
use rowx_postgres::types::{Matcher, TYPE_TABLE};
use rowx_postgres::{Kind, Type};
use rowx_py_core::row::Members;

pub use extract::{PyParam, extract};

use crate::errors::decode_error;

// a domain is transparent: it behaves as its base type, however deeply nested
fn resolve(ty: &Type) -> &Type {
    match ty.kind() {
        Kind::Domain(base) => resolve(base),
        _ => ty,
    }
}

// a range is supported when the table has a row for its subtype's range
fn is_supported_range(ty: &Type) -> bool {
    matches!(ty.kind(), Kind::Range(subtype) if TYPE_TABLE
        .iter()
        .any(|info| info.matcher == Matcher::RangeKind(subtype.oid())))
}

// extension types are matched by name here; the prepare step already refused any same-named type that
// the extension does not own, so no codec sees one
fn is_citext(ty: &Type) -> bool {
    matches!(ty.kind(), Kind::Simple) && ty.name() == "citext"
}

fn is_extension(ty: &Type) -> bool {
    matches!(ty.kind(), Kind::Simple) && extension::is_extension_type(ty)
}

/// One arm per type family; an `interval` becomes a `timedelta`.
///
/// # Errors
/// `DecodeError` for an unsupported type or a malformed value.
pub fn decode<'py>(py: Python<'py>, ty: &Type, raw: Option<&[u8]>) -> PyResult<Bound<'py, PyAny>> {
    decode_with(py, ty, raw, Choice::default())
}

/// What the annotation picks for a column, also inside an array.
#[derive(Debug, Clone, Copy, Default)]
pub struct Choice<'a> {
    // an `interval` is a lossless `rowx_postgres.Interval` instead of a `timedelta`
    pub as_span: bool,
    // an enum label is read as the `StrEnum` member with that value
    pub members: Option<&'a Members>,
}

/// `decode`, with the annotation's choices.
///
/// # Errors
/// `DecodeError` for an unsupported type or a malformed value.
pub fn decode_with<'py>(
    py: Python<'py>,
    ty: &Type,
    raw: Option<&[u8]>,
    choice: Choice<'_>,
) -> PyResult<Bound<'py, PyAny>> {
    let Some(raw) = raw else {
        return Ok(py.None().into_bound(py));
    };
    let ty = resolve(ty);
    let as_span = choice.as_span;
    // an array hands the members to its elements
    if let Some(members) = choice.members
        && !matches!(ty.kind(), Kind::Array(_))
    {
        return str_enum::decode(py, ty, raw, members);
    }
    match *ty {
        Type::BOOL | Type::INT2 | Type::INT4 | Type::INT8 => int::decode(py, ty, raw),
        Type::OID => numeric::decode_oid(py, raw),
        Type::FLOAT4 | Type::FLOAT8 => float::decode(py, ty, raw),
        Type::NUMERIC => numeric::decode(py, raw),
        Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME => text::decode(py, ty, raw),
        Type::CHAR => text::decode_char(py, raw),
        Type::BYTEA => Ok(bytes::decode(py, raw)),
        Type::UUID => uuid::decode(py, raw),
        Type::INET | Type::CIDR => network::decode(py, ty, raw),
        Type::MACADDR | Type::MACADDR8 => mac::decode(py, ty, raw),
        Type::JSON | Type::JSONB => json::decode(py, ty, raw),
        Type::DATE => temporal::decode_date(py, raw),
        Type::TIME => temporal::decode_time(py, raw),
        Type::TIMETZ => temporal::decode_timetz(py, raw),
        Type::TIMESTAMP | Type::TIMESTAMPTZ => temporal::decode_timestamp(py, ty, raw),
        Type::INTERVAL if as_span => temporal::decode_interval_leaf(py, raw),
        Type::INTERVAL => temporal::decode_interval(py, raw),
        Type::MONEY => money::decode(py, raw),
        Type::BIT | Type::VARBIT => bits::decode(py, ty, raw),
        Type::POINT
        | Type::LINE
        | Type::LSEG
        | Type::BOX
        | Type::PATH
        | Type::POLYGON
        | Type::CIRCLE => geometric::decode(py, ty, raw),
        _ if matches!(ty.kind(), Kind::Enum(_)) || is_citext(ty) => text::decode(py, ty, raw),
        _ if is_extension(ty) => extension::decode(py, ty, raw),
        _ if matches!(ty.kind(), Kind::Array(_)) => array::decode(py, ty, raw, choice),
        _ if is_supported_range(ty) => range::decode(py, ty, raw),
        // void arrives as an empty, non-NULL value
        Type::VOID => Ok(py.None().into_bound(py)),
        _ => Err(decode_error(
            py,
            &format!("no decoder for the postgres type {}", ty.name()),
        )),
    }
}

// where a value goes: a scalar parameter keeps each type's own format, while an array element or a range
// bound is always binary
#[derive(Clone, Copy, PartialEq, Eq)]
enum Slot {
    Scalar,
    Element,
}

pub(crate) fn encode_one(ty: &Type, param: &PyParam) -> Result<Param, String> {
    encode_in(ty, param, Slot::Scalar)
}

/// Binary form of an array element or range bound; never a text-format value.
pub(crate) fn encode_element(ty: &Type, param: &PyParam) -> Result<Param, String> {
    encode_in(ty, param, Slot::Element)
}

fn encode_in(ty: &Type, param: &PyParam, slot: Slot) -> Result<Param, String> {
    let element = slot == Slot::Element;
    if matches!(param, PyParam::Null) {
        return Ok(Param::null());
    }
    let ty = resolve(ty);
    let is_enum = matches!(ty.kind(), Kind::Enum(_));
    let is_array = matches!(ty.kind(), Kind::Array(_));
    let accepted = TYPE_TABLE
        .iter()
        .find(|info| match info.matcher {
            Matcher::Oid(oid) => oid == ty.oid(),
            Matcher::EnumKind => is_enum,
            Matcher::ArrayKind => is_array,
            Matcher::ExtNamed(name, _) => matches!(ty.kind(), Kind::Simple) && name == ty.name(),
            Matcher::RangeKind(oid) => {
                matches!(ty.kind(), Kind::Range(subtype) if subtype.oid() == oid)
            }
            Matcher::DomainKind => false,
        })
        // json takes any value; json.dumps is the arbiter
        .is_some_and(|info| {
            info.accepted_params.contains(&"object")
                || info.accepted_params.contains(&param.type_name())
        });
    if !accepted {
        return Err(format!(
            "a Python {} is not accepted for {}",
            param.type_name(),
            ty.name()
        ));
    }
    match *ty {
        Type::BOOL | Type::INT2 | Type::INT4 | Type::INT8 => {
            int::encode(ty, param).map(Param::binary)
        }
        Type::OID => numeric::encode_oid(param).map(Param::binary),
        Type::FLOAT4 | Type::FLOAT8 => float::encode(ty, param).map(Param::binary),
        // a scalar numeric travels as text so any Decimal or int keeps full precision
        Type::NUMERIC if element => numeric::encode_binary(param).map(Param::binary),
        Type::NUMERIC => numeric::encode(param).map(Param::text),
        Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME => {
            text::encode(ty, param).map(Param::binary)
        }
        Type::CHAR => text::encode_char(param).map(Param::binary),
        Type::BYTEA => bytes::encode(param).map(Param::binary),
        Type::UUID if element => uuid::encode_binary(param),
        Type::UUID => uuid::encode(param),
        Type::INET | Type::CIDR => network::encode(ty, param),
        Type::MACADDR | Type::MACADDR8 => mac::encode(ty, param),
        Type::JSON | Type::JSONB if element => json::encode_binary(ty, param).map(Param::binary),
        Type::JSON | Type::JSONB => json::encode(param).map(Param::text),
        Type::DATE => temporal_enc::encode_date(param).map(Param::binary),
        Type::TIME => temporal_enc::encode_time(param).map(Param::binary),
        Type::TIMETZ if element => temporal_enc::encode_timetz_binary(param).map(Param::binary),
        // a scalar timetz travels as text so the offset needs no sign flip
        Type::TIMETZ => temporal_enc::encode_timetz(param).map(Param::text),
        Type::TIMESTAMP => temporal_enc::encode_timestamp(param).map(Param::binary),
        Type::TIMESTAMPTZ => temporal_enc::encode_timestamptz(param).map(Param::binary),
        Type::INTERVAL => temporal_enc::encode_interval(param).map(Param::binary),
        Type::MONEY => money::encode(param),
        Type::BIT | Type::VARBIT => bits::encode(ty, param),
        Type::POINT
        | Type::LINE
        | Type::LSEG
        | Type::BOX
        | Type::PATH
        | Type::POLYGON
        | Type::CIRCLE => geometric::encode(ty, param),
        _ if is_enum && element => text::encode(ty, param).map(Param::binary),
        // a scalar enum label is sent as text so the server resolves it
        _ if is_enum => text::encode(ty, param).map(Param::text),
        _ if is_citext(ty) => text::encode(ty, param).map(Param::binary),
        _ if is_extension(ty) => extension::encode(ty, param),
        _ if is_array => array_enc::encode(ty, param),
        _ if is_supported_range(ty) => range::encode(ty, param),
        _ => Err(format!("no encoder for the postgres type {}", ty.name())),
    }
}

/// Encodes every parameter against the statement's parameter types; runs without the GIL.
///
/// # Errors
/// `Interface` when the count differs from the statement's, `Encode` naming `$n` otherwise.
pub fn encode_all(params: &[PyParam], types: &[Type]) -> Result<Vec<Param>, Error> {
    if params.len() != types.len() {
        return Err(Error::Interface(format!(
            "the query takes {} parameters but {} were given",
            types.len(),
            params.len()
        )));
    }
    params
        .iter()
        .zip(types)
        .enumerate()
        .map(|(index, (param, ty))| {
            encode_one(ty, param).map_err(|msg| Error::Encode(format!("${}: {msg}", index + 1)))
        })
        .collect()
}
