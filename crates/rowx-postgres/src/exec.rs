use std::future::{Future, poll_fn, ready};
use std::pin::Pin;
use std::sync::Arc;
use std::task::Poll;

use bytes::BytesMut;
use futures_util::{FutureExt, TryStreamExt, pin_mut};
pub use rowx_core::row_shape::Shape;
use rowx_core::row_shape::{Mapping, check_nulls, check_shape, column_mask};
use tokio_postgres::types::{FromSql, IsNull, ToSql, Type, to_sql_checked};
use tokio_postgres::{Client, Column, Row, RowStream, SimpleQueryMessage, Statement};

use crate::conn::is_blank;
use crate::describe;
use crate::error::Error;
use crate::stmt_cache::StmtCache;

/// The undecoded bytes of one cell (`None` for NULL); accepts every Postgres type.
#[derive(Debug, Clone, Copy)]
pub struct Raw<'a>(pub Option<&'a [u8]>);

impl<'a> FromSql<'a> for Raw<'a> {
    fn from_sql(
        _ty: &Type,
        raw: &'a [u8],
    ) -> Result<Self, Box<dyn std::error::Error + Sync + Send>> {
        Ok(Self(Some(raw)))
    }

    fn from_sql_null(_ty: &Type) -> Result<Self, Box<dyn std::error::Error + Sync + Send>> {
        Ok(Self(None))
    }

    fn accepts(_ty: &Type) -> bool {
        true
    }
}

/// One encoded parameter, ready for Bind. The bytes are never printed, since
/// tokio-postgres logs parameters through `Debug`.
#[derive(Clone)]
pub struct Param {
    value: Option<Vec<u8>>,
    format: tokio_postgres::types::Format,
}

impl Param {
    #[must_use]
    pub const fn null() -> Self {
        Self {
            value: None,
            format: tokio_postgres::types::Format::Binary,
        }
    }

    #[must_use]
    pub const fn binary(value: Vec<u8>) -> Self {
        Self {
            value: Some(value),
            format: tokio_postgres::types::Format::Binary,
        }
    }

    #[must_use]
    pub const fn text(value: Vec<u8>) -> Self {
        Self {
            value: Some(value),
            format: tokio_postgres::types::Format::Text,
        }
    }

    #[must_use]
    pub const fn is_text(&self) -> bool {
        matches!(self.format, tokio_postgres::types::Format::Text)
    }

    #[must_use]
    pub fn value(&self) -> Option<&[u8]> {
        self.value.as_deref()
    }
}

impl std::fmt::Debug for Param {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Param(<redacted>)")
    }
}

impl ToSql for Param {
    fn to_sql(
        &self,
        _ty: &Type,
        out: &mut BytesMut,
    ) -> Result<IsNull, Box<dyn std::error::Error + Sync + Send>> {
        let Some(bytes) = &self.value else {
            return Ok(IsNull::Yes);
        };
        out.extend_from_slice(bytes);
        Ok(IsNull::No)
    }

    fn accepts(_ty: &Type) -> bool {
        true
    }

    fn encode_format(&self, _ty: &Type) -> tokio_postgres::types::Format {
        self.format
    }

    to_sql_checked!();
}

/// Encodes the caller's parameters against the types the server reported for the statement.
pub trait Encode: Sync {
    /// # Errors
    /// `Interface` for a count mismatch, `Encode` when a value does not fit its parameter type.
    fn encode(&self, types: &[Type]) -> Result<Vec<Param>, Error>;
}

impl<F: Fn(&[Type]) -> Result<Vec<Param>, Error> + Sync> Encode for F {
    fn encode(&self, types: &[Type]) -> Result<Vec<Param>, Error> {
        self(types)
    }
}

const TXN_HINT: &str = "schema changed inside a transaction; ROLLBACK and retry";

// the statement for `sql`, and whether it came from the cache
async fn prepare(
    client: &Client,
    cache: &mut StmtCache<Statement>,
    sql: &str,
) -> Result<(Statement, bool), Error> {
    if let Some(stmt) = cache.get(sql) {
        return Ok((stmt, true));
    }
    let stmt = client.prepare(sql).await?;
    reject_impostors(client, &stmt).await?;
    cache.insert(sql, stmt.clone());
    Ok((stmt, false))
}

// the codecs pick an extension type by name, so a same-named type from elsewhere must not get them;
// the owner lookup runs only when a statement mentions such a name, and only on a cache miss
async fn reject_impostors(client: &Client, stmt: &Statement) -> Result<(), Error> {
    let types = || {
        stmt.params()
            .iter()
            .chain(stmt.columns().iter().map(tokio_postgres::Column::type_))
    };
    let candidates = describe::extension_candidates(types());
    if candidates.is_empty() {
        return Ok(());
    }
    let owners = describe::extension_owners(client, &candidates).await?;
    describe::impostor(types(), &owners).map_or(Ok(()), |name| {
        Err(Error::Decode(format!(
            "the type {name} is not owned by the extension that defines a type of that name, \
             so rowx has no codec for it"
        )))
    })
}

enum Retry {
    Revalidate,
    Missing,
}

fn retry_kind(err: &Error) -> Option<Retry> {
    let Error::Db {
        sqlstate, routine, ..
    } = err
    else {
        return None;
    };
    match &**sqlstate {
        "0A000" if routine.as_deref() == Some("RevalidateCachedQuery") => Some(Retry::Revalidate),
        "26000" => Some(Retry::Missing),
        _ => None,
    }
}

fn with_txn_hint(err: Error) -> Error {
    match err {
        Error::Db {
            sqlstate,
            message,
            detail,
            position,
            routine,
            ..
        } => Error::Db {
            sqlstate,
            message,
            detail,
            hint: Some(TXN_HINT.into()),
            position,
            routine,
        },
        other => other,
    }
}

// one retry at most: a stale cached plan (0A000) re-prepares, a vanished statement (26000) clears the cache
#[derive(Default)]
pub(crate) struct Retrier {
    spent: bool,
    original: Option<Error>,
}

impl Retrier {
    // Ok means the caller should run the operation again
    pub(crate) fn on_error(
        &mut self,
        err: Error,
        cache: &mut StmtCache<Statement>,
        sql: &str,
    ) -> Result<(), Error> {
        if self.spent {
            return Err(match self.original.take() {
                // inside a transaction the failed statement aborted it, so the retry cannot succeed
                Some(original) if matches!(&err, Error::Db { sqlstate, .. } if &**sqlstate == "25P02") => {
                    with_txn_hint(original)
                }
                _ => err,
            });
        }
        match retry_kind(&err) {
            Some(Retry::Revalidate) => {
                cache.remove(sql);
                self.original = Some(err);
            }
            Some(Retry::Missing) => cache.clear(),
            None => return Err(err),
        }
        self.spent = true;
        Ok(())
    }
}

/// The rows, and the column-to-field mapping when the shape is named.
pub type Fetched = (Vec<Row>, Option<Mapping>);

/// # Errors
/// `RowShape` for an arity, scalar or NULL-mask violation, `Shape` for a mapping failure,
/// `NullField` for a NULL in a non-nullable mapped field, `Db`/`Interface` for driver failures.
pub async fn fetch(
    client: &Client,
    cache: &mut StmtCache<Statement>,
    sql: &str,
    shape: &Shape<'_>,
    encode: impl Encode,
) -> Result<Fetched, Error> {
    let mut retrier = Retrier::default();
    loop {
        match fetch_once(client, cache, sql, shape, &encode).await {
            Ok(fetched) => return Ok(fetched),
            Err(err) => retrier.on_error(err, cache, sql)?,
        }
    }
}

async fn fetch_once(
    client: &Client,
    cache: &mut StmtCache<Statement>,
    sql: &str,
    shape: &Shape<'_>,
    encode: &impl Encode,
) -> Result<Fetched, Error> {
    let (stream, mapping, stmt) = open(client, cache, sql, shape, encode).await?;
    collect(stream, mapping, &stmt, shape).await
}

// reads a response to its end, checking the NULLs
async fn collect(
    stream: RowStream,
    mapping: Option<Mapping>,
    stmt: &Statement,
    shape: &Shape<'_>,
) -> Result<Fetched, Error> {
    pin_mut!(stream);
    let owned = mapping
        .as_ref()
        .map(|m| column_mask(shape, m))
        .transpose()?;
    let mask = if mapping.is_some() {
        owned.as_deref()
    } else {
        shape.mask
    };
    let names = if mask.is_some() {
        column_names(stmt.columns())
    } else {
        Vec::new()
    };
    let mut rows = Vec::new();
    while let Some(row) = stream.try_next().await? {
        if let Some(mask) = mask {
            check_row_nulls(&row, &names, rows.len(), mask, mapping.as_ref())?;
        }
        rows.push(row);
        if shape.limit_one {
            // read to the end, so the encoding watch has seen the response's last report; a failure
            // after the first row is not this call's
            while let Ok(Some(_)) = stream.try_next().await {}
            break;
        }
    }
    Ok((rows, mapping))
}

fn column_names(columns: &[Column]) -> Vec<String> {
    columns.iter().map(|c| c.name().to_owned()).collect()
}

// the shared shape check over the statement's raw column names
fn check_columns(shape: &Shape<'_>, columns: &[Column]) -> Result<Option<Mapping>, Error> {
    let names: Vec<&str> = columns.iter().map(Column::name).collect();
    Ok(check_shape(shape, &names)?)
}

fn check_row_nulls(
    row: &Row,
    names: &[String],
    row_index: usize,
    mask: &[bool],
    mapping: Option<&Mapping>,
) -> Result<(), Error> {
    Ok(check_nulls(names, row_index, mask, mapping, |index| {
        row.try_get::<_, Raw>(index)
            .map(|raw| raw.0.is_none())
            .map_err(Error::from)
    })?)
}

// prepare, shape check, encode and send; errors here all precede the first row, so the retrier wraps it
async fn open(
    client: &Client,
    cache: &mut StmtCache<Statement>,
    sql: &str,
    shape: &Shape<'_>,
    encode: &impl Encode,
) -> Result<(RowStream, Option<Mapping>, Statement), Error> {
    let (stmt, mapping, params) = bind(client, cache, sql, shape, encode).await?;
    Ok((client.query_raw(&stmt, &params).await?, mapping, stmt))
}

// everything `open` does before it sends
async fn bind(
    client: &Client,
    cache: &mut StmtCache<Statement>,
    sql: &str,
    shape: &Shape<'_>,
    encode: &impl Encode,
) -> Result<(Statement, Option<Mapping>, Vec<Param>), Error> {
    let (mut stmt, cached) = prepare(client, cache, sql).await?;
    if cached && check_columns(shape, stmt.columns()).is_err() {
        // a schema change since caching can alter the columns, and the server only reports it on
        // execution, which the shape check would prevent; judge the shape on a fresh prepare
        cache.remove(sql);
        (stmt, _) = prepare(client, cache, sql).await?;
    }
    // checked before executing so a statement with no rows still reports a wrong shape
    let mapping = check_columns(shape, stmt.columns())?;
    let params = encode.encode(stmt.params())?;
    Ok((stmt, mapping, params))
}

/// The response to a statement that is already on the wire; it borrows neither the client nor the
/// cache.
pub(crate) type Response<'a, T> = Pin<Box<dyn Future<Output = Result<T, Error>> + Send + 'a>>;

/// Says at the last moment whether a prepared statement may still be sent.
pub(crate) type MaySend<'a> = dyn Fn() -> Result<(), Error> + Sync + 'a;

// tokio-postgres queues a request on the first poll of its future, so polling once here puts the
// statements on the wire in the order they are sent through this function
async fn dispatch<'a, T: Send + 'a>(
    request: impl Future<Output = Result<T, Error>> + Send + 'a,
) -> Response<'a, T> {
    let mut response: Response<'a, T> = Box::pin(request);
    match poll_fn(|cx| Poll::Ready(response.as_mut().poll(cx))).await {
        Poll::Ready(result) => Box::pin(ready(result)),
        Poll::Pending => response,
    }
}

/// `fetch`, split after the send.
pub(crate) async fn send_fetch<'a>(
    client: Arc<Client>,
    cache: &mut StmtCache<Statement>,
    sql: &str,
    shape: &'a Shape<'_>,
    encode: &impl Encode,
    may_send: &MaySend<'_>,
) -> Result<Response<'a, Fetched>, Error> {
    let (stmt, mapping, params) = bind(&client, cache, sql, shape, encode).await?;
    may_send()?;
    let sent = dispatch(async move {
        let stream = client.query_raw(&stmt, &params).await?;
        // the handle is not needed to read, and it would hold up a close
        drop(client);
        Ok((stream, stmt))
    })
    .await;
    Ok(Box::pin(async move {
        let (stream, stmt) = sent.await?;
        collect(stream, mapping, &stmt, shape).await
    }))
}

/// `execute`, split after the send.
pub(crate) async fn send_execute(
    client: Arc<Client>,
    cache: &mut StmtCache<Statement>,
    sql: &str,
    encode: &impl Encode,
    may_send: &MaySend<'_>,
) -> Result<Response<'static, u64>, Error> {
    let (stmt, _) = prepare(&client, cache, sql).await?;
    let params = encode.encode(stmt.params())?;
    may_send()?;
    Ok(dispatch(async move { Ok(client.execute_raw(&stmt, &params).await?) }).await)
}

/// One trip of a stream.
#[derive(Debug)]
pub enum Batch {
    /// At least one row, at most `batch_size`.
    Rows(Vec<Row>),
    /// The stream is over. `rows_affected` is `None` when it ended in an error.
    End { rows_affected: Option<u64> },
}

/// The streaming consumer behind `fetch`-style iteration; dropping it discards the rest of the result.
pub struct RowBatches {
    stream: Option<Pin<Box<RowStream>>>,
    mask: Option<Vec<bool>>,
    // the raw column names, kept only when there is a mask to check
    names: Vec<String>,
    mapping: Option<Mapping>,
    batch_size: usize,
    pending: Option<Error>,
    rows_affected: Option<u64>,
    // rows handed out by earlier batches, so a NULL error can name its row
    delivered: usize,
}

impl std::fmt::Debug for RowBatches {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("RowBatches")
            .field("open", &self.stream.is_some())
            .field("batch_size", &self.batch_size)
            .finish_non_exhaustive()
    }
}

impl RowBatches {
    /// The column-to-field mapping of a named shape; fixed for the whole stream.
    #[must_use]
    pub const fn mapping(&self) -> Option<&Mapping> {
        self.mapping.as_ref()
    }

    /// Waits for one row, then takes the rows that are ready without waiting, up to `batch_size`.
    /// A failure after some rows were taken is returned by the next call.
    ///
    /// # Errors
    /// `RowShape` for a NULL-mask violation, `Db`/`Interface` for driver failures.
    pub async fn next_batch(&mut self) -> Result<Batch, Error> {
        if let Some(err) = self.pending.take() {
            return Err(err);
        }
        let Some(stream) = self.stream.as_mut() else {
            return Ok(Batch::End {
                rows_affected: self.rows_affected,
            });
        };
        let mut rows = Vec::new();
        loop {
            let next = if rows.is_empty() {
                stream.try_next().await
            } else {
                match stream.try_next().now_or_never() {
                    Some(next) => next,
                    None => break,
                }
            };
            let err = match next {
                Ok(Some(row)) => {
                    let checked = self.mask.as_deref().map_or(Ok(()), |m| {
                        check_row_nulls(
                            &row,
                            &self.names,
                            self.delivered + rows.len(),
                            m,
                            self.mapping.as_ref(),
                        )
                    });
                    match checked {
                        Ok(()) => {
                            rows.push(row);
                            if rows.len() >= self.batch_size {
                                break;
                            }
                            continue;
                        }
                        Err(err) => err,
                    }
                }
                Ok(None) => {
                    self.rows_affected = stream.rows_affected();
                    self.stream = None;
                    if rows.is_empty() {
                        return Ok(Batch::End {
                            rows_affected: self.rows_affected,
                        });
                    }
                    break;
                }
                Err(err) => err.into(),
            };
            // the rows before the failure go out first
            self.stream = None;
            if rows.is_empty() {
                return Err(err);
            }
            self.pending = Some(err);
            break;
        }
        self.delivered += rows.len();
        Ok(Batch::Rows(rows))
    }
}

/// # Errors
/// Anything `fetch` reports before the first row; later failures come from `next_batch`.
pub async fn stream(
    client: &Client,
    cache: &mut StmtCache<Statement>,
    sql: &str,
    shape: &Shape<'_>,
    encode: impl Encode,
    batch_size: usize,
) -> Result<RowBatches, Error> {
    let mut retrier = Retrier::default();
    let (stream, mapping, stmt) = loop {
        match open(client, cache, sql, shape, &encode).await {
            Ok(opened) => break opened,
            Err(err) => retrier.on_error(err, cache, sql)?,
        }
    };
    let mask = mapping.as_ref().map_or_else(
        || Ok(shape.mask.map(<[bool]>::to_vec)),
        |m| column_mask(shape, m).map(Some),
    )?;
    let names = if mask.is_some() {
        column_names(stmt.columns())
    } else {
        Vec::new()
    };
    Ok(RowBatches {
        stream: Some(Box::pin(stream)),
        mask,
        names,
        mapping,
        batch_size: batch_size.max(1),
        pending: None,
        rows_affected: None,
        delivered: 0,
    })
}

/// # Errors
/// `Db`/`Interface` for driver failures, `Encode` for a parameter that does not fit.
pub async fn execute(
    client: &Client,
    cache: &mut StmtCache<Statement>,
    sql: &str,
    encode: impl Encode,
) -> Result<u64, Error> {
    let mut retrier = Retrier::default();
    loop {
        match execute_once(client, cache, sql, &encode).await {
            Ok(count) => return Ok(count),
            Err(err) => retrier.on_error(err, cache, sql)?,
        }
    }
}

async fn execute_once(
    client: &Client,
    cache: &mut StmtCache<Statement>,
    sql: &str,
    encode: &impl Encode,
) -> Result<u64, Error> {
    let (stmt, _) = prepare(client, cache, sql).await?;
    let params = encode.encode(stmt.params())?;
    Ok(client.execute_raw(&stmt, &params).await?)
}

// what tokio-postgres says for a message a simple query has no place for, which is how it meets a COPY
// to or from the client; the kind of the error is private and its text fixed
const UNEXPECTED_MESSAGE: &str = "unexpected message from server";
// the server's answer to a query that arrives while it waits for COPY data
const PROTOCOL_VIOLATION: &str = "08P01";

/// How a script ended.
#[derive(Debug)]
pub struct ScriptRun {
    pub result: Result<Vec<u64>, Error>,
    /// The client and the server no longer agree on where the conversation is, so the connection must
    /// be abandoned.
    pub desynced: bool,
}

/// Runs every statement of `sql` in one simple `Query` and returns the count each one reported.
///
/// Rows are discarded. The server runs the statements as one implicit transaction unless the text
/// itself holds transaction control, and stops at the first error. A `COPY` to or from the client is an
/// error. `COPY ... TO STDOUT` is reported after the script ran to its end; `COPY ... FROM STDIN` leaves
/// the run desynced.
pub async fn execute_script(client: &Client, sql: &str) -> ScriptRun {
    let synced = |result| ScriptRun {
        result,
        desynced: false,
    };
    // the server answers a blank script as it does one statement that changed nothing
    if is_blank(sql) {
        return synced(Ok(Vec::new()));
    }
    let stream = match client.simple_query_raw(sql).await {
        Ok(stream) => stream,
        Err(err) => return synced(Err(err.into())),
    };
    pin_mut!(stream);
    let mut counts = Vec::new();
    loop {
        match stream.try_next().await {
            Ok(Some(SimpleQueryMessage::CommandComplete(count))) => counts.push(count),
            Ok(Some(_)) => {}
            Ok(None) => return synced(Ok(counts)),
            Err(err) if err.to_string() == UNEXPECTED_MESSAGE => break,
            Err(err) => return synced(Err(err.into())),
        }
    }
    // A server in copy-in mode waits for data for ever. A second query makes it give up: it answers the
    // script with a protocol violation and swallows the query. A server that is sending copy data
    // queues the query and carries on with the script.
    let probe = client.simple_query_raw("").await;
    loop {
        match stream.try_next().await {
            Ok(Some(_)) => {}
            Ok(None) => break,
            // the rest of the copy, one message at a time
            Err(err) if err.to_string() == UNEXPECTED_MESSAGE => {}
            Err(err) => {
                let err = Error::from(err);
                let desynced = !matches!(&err, Error::Db { sqlstate, .. } if &**sqlstate != PROTOCOL_VIOLATION);
                return ScriptRun {
                    result: Err(if desynced { copy_from_client() } else { err }),
                    desynced,
                };
            }
        }
    }
    drop(probe);
    synced(Err(Error::Interface(
        "a script cannot COPY to the client; its statements still ran".to_owned(),
    )))
}

fn copy_from_client() -> Error {
    Error::Interface("a script cannot COPY from the client; the connection was closed".to_owned())
}
