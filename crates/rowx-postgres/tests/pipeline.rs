// pub, so the shared helpers are reachable from the crate root and need no visibility waiver
pub mod common;

use std::sync::Arc;
use std::time::Duration;

use common::TestResult;
use common::fake_server::{Scripted, Session};
use rowx_core::error::CoreError;
use rowx_core::state::{Phase, State};
use rowx_postgres::Type;
use rowx_postgres::cancel::{Cancel, PgBackend};
use rowx_postgres::conn::Connection;
use rowx_postgres::dsn::ConnectOptions;
use rowx_postgres::error::Error;
use rowx_postgres::exec::{Encode, Param, Shape};
use rowx_postgres::pipeline::{Call, Pipeline};
use tokio::runtime::Handle;
use tokio::sync::Mutex;

fn no_params() -> impl Encode + Send {
    |_: &[Type]| -> Result<Vec<Param>, Error> { Ok(Vec::new()) }
}

async fn open() -> TestResult<(Session, Cancel, Pipeline)> {
    let server = Scripted::bind()?;
    let dsn = format!(
        "postgres://rowx@127.0.0.1:{}/rowx?sslmode=disable",
        server.port()
    );
    let accepted = tokio::task::spawn_blocking(move || server.accept());
    let handle = Handle::current();
    let conn = Connection::connect(&ConnectOptions::from_dsn(&dsn)?, &handle).await?;
    let cancel = Cancel {
        state: Arc::new(State::default()),
        backend: PgBackend {
            target: conn.cancel_target(),
            conn: Arc::new(Mutex::new(conn)),
        },
        handle,
    };
    let claim = cancel.state.claim()?.ok_or("the connection is settling")?;
    let pipeline = Pipeline::open(cancel.clone(), claim);
    Ok((accepted.await??, cancel, pipeline))
}

fn execute(pipeline: &Pipeline, sql: &'static str) -> Result<Call<u64>, Error> {
    pipeline.submit(move |session| async move { session.execute(sql, no_params()).await })
}

// answers the prepare of the next statement and takes its execution, without answering that
fn sent(server: &mut Session) -> TestResult {
    assert_eq!(server.request()?, "PD");
    server.prepared()?;
    assert_eq!(server.request()?, "BE");
    Ok(())
}

#[tokio::test(flavor = "multi_thread")]
async fn a_statement_is_sent_while_the_one_before_it_is_unanswered() -> TestResult {
    let (mut server, cancel, pipeline) = open().await?;
    let first = execute(&pipeline, "first")?;
    let second = execute(&pipeline, "second")?;
    // the first is never answered before the second has arrived in full
    sent(&mut server)?;
    assert_eq!(server.request()?, "PD");
    // the answers arrive in the order the requests were made
    server.completed(1)?;
    server.prepared()?;
    assert_eq!(server.request()?, "BE");
    server.completed(2)?;
    assert_eq!(second.wait().await?, 2);
    assert_eq!(first.wait().await?, 1);
    assert_eq!(cancel.state.claim().err(), Some(CoreError::Busy));
    assert!(!pipeline.finish().await);
    assert_eq!(cancel.state.phase(), Phase::Idle);
    assert!(!server.has_cancel());
    Ok(())
}

#[tokio::test(flavor = "multi_thread")]
async fn a_failed_statement_leaves_its_neighbour_alone() -> TestResult {
    let (mut server, _cancel, pipeline) = open().await?;
    let first = execute(&pipeline, "first")?;
    let second = execute(&pipeline, "second")?;
    sent(&mut server)?;
    assert_eq!(server.request()?, "PD");
    server.failed("23505")?;
    server.prepared()?;
    assert_eq!(server.request()?, "BE");
    server.completed(2)?;
    let error = first.wait().await.err();
    assert!(
        matches!(&error, Some(Error::Db { sqlstate, .. }) if &**sqlstate == "23505"),
        "{error:?}"
    );
    assert_eq!(second.wait().await?, 2);
    assert!(pipeline.finish().await);
    Ok(())
}

#[tokio::test(flavor = "multi_thread")]
async fn an_abandoned_statement_is_cancelled_only_once_nothing_else_is_waited_for() -> TestResult {
    let (mut server, cancel, pipeline) = open().await?;
    let abandoned = execute(&pipeline, "slow")?;
    let waited = execute(&pipeline, "waited")?;
    sent(&mut server)?;
    assert_eq!(server.request()?, "PD");
    drop(abandoned);
    let finished = tokio::spawn(pipeline.finish());
    // a neighbour is still waited for, so no request may go out that could stop it
    server.completed(1)?;
    server.prepared()?;
    assert_eq!(server.request()?, "BE");
    assert!(!server.has_cancel());
    server.completed(2)?;
    assert_eq!(waited.wait().await?, 2);
    assert!(finished.await?);
    assert!(!server.has_cancel());
    assert_eq!(cancel.state.phase(), Phase::Idle);
    Ok(())
}

#[tokio::test(flavor = "multi_thread")]
async fn ending_with_only_abandoned_statements_cancels_them() -> TestResult {
    let (mut server, cancel, pipeline) = open().await?;
    let abandoned = execute(&pipeline, "slow")?;
    sent(&mut server)?;
    drop(abandoned);
    // the pipeline is still open, and a later statement could be queued behind this one
    assert!(!server.has_cancel());
    let finished = tokio::spawn(pipeline.finish());
    server.cancel_requested()?;
    assert_eq!(cancel.state.claim().err(), Some(CoreError::Busy));
    server.failed("57014")?;
    assert!(finished.await?);
    assert_eq!(cancel.state.phase(), Phase::Idle);
    assert!(cancel.state.maybe_in_txn());
    Ok(())
}

#[tokio::test(flavor = "multi_thread")]
async fn a_statement_abandoned_before_it_is_sent_never_runs() -> TestResult {
    let (mut server, _cancel, pipeline) = open().await?;
    let first = execute(&pipeline, "first")?;
    let abandoned = execute(&pipeline, "abandoned")?;
    let third = execute(&pipeline, "third")?;
    assert_eq!(server.request()?, "PD");
    // the first is still being prepared, so the second cannot have been sent
    drop(abandoned);
    server.prepared()?;
    assert_eq!(server.request()?, "BE");
    // the next request is the third statement's
    assert_eq!(server.request()?, "PD");
    server.completed(1)?;
    server.prepared()?;
    assert_eq!(server.request()?, "BE");
    server.completed(3)?;
    assert_eq!(first.wait().await?, 1);
    assert_eq!(third.wait().await?, 3);
    assert!(pipeline.finish().await);
    assert!(!server.has_cancel());
    Ok(())
}

#[tokio::test(flavor = "multi_thread")]
async fn a_statement_abandoned_while_it_is_prepared_never_runs() -> TestResult {
    let (mut server, _cancel, pipeline) = open().await?;
    let executed = execute(&pipeline, "executed")?;
    assert_eq!(server.request()?, "PD");
    drop(executed);
    let fetched = pipeline.submit(|session| async move {
        session
            .fetch("fetched", &Shape::default(), no_params())
            .await
    })?;
    let waited = execute(&pipeline, "waited")?;
    server.prepared()?;
    // not the execution of the first, but the prepare of the second
    assert_eq!(server.request()?, "PD");
    drop(fetched);
    server.prepared()?;
    sent(&mut server)?;
    server.completed(3)?;
    assert_eq!(waited.wait().await?, 3);
    assert!(pipeline.finish().await);
    assert!(!server.has_cancel());
    Ok(())
}

#[tokio::test(flavor = "multi_thread")]
async fn a_statement_being_prepared_when_the_pipeline_is_torn_down_never_runs() -> TestResult {
    let (mut server, cancel, pipeline) = open().await?;
    let running = execute(&pipeline, "running")?;
    assert_eq!(server.request()?, "PD");
    pipeline.teardown_handle().run();
    server.prepared()?;
    assert!(running.wait().await.is_err());
    pipeline.finish().await;
    assert_eq!(cancel.state.phase(), Phase::Idle);
    // the client hangs up without having sent the execution
    drop((cancel, pipeline));
    assert!(server.request().is_err());
    Ok(())
}

#[tokio::test(flavor = "multi_thread")]
async fn a_statement_that_changes_the_session_holds_back_the_next_one() -> TestResult {
    let (mut server, _cancel, pipeline) = open().await?;
    let set = execute(&pipeline, "SET a.b = 'c'")?;
    let next = execute(&pipeline, "next")?;
    sent(&mut server)?;
    server.completed(0)?;
    assert_eq!(set.wait().await?, 0);
    sent(&mut server)?;
    server.completed(1)?;
    assert_eq!(next.wait().await?, 1);
    assert!(!pipeline.finish().await);
    Ok(())
}

#[tokio::test(flavor = "multi_thread")]
async fn copy_is_refused_without_reaching_the_server() -> TestResult {
    let (mut server, _cancel, pipeline) = open().await?;
    let copy = execute(&pipeline, "COPY t FROM STDIN")?;
    let next = execute(&pipeline, "next")?;
    sent(&mut server)?;
    server.completed(1)?;
    let error = copy.wait().await.err();
    assert!(
        matches!(&error, Some(Error::Interface(message)) if message.contains("COPY")),
        "{error:?}"
    );
    assert_eq!(next.wait().await?, 1);
    Ok(())
}

#[tokio::test(flavor = "multi_thread")]
async fn a_torn_down_pipeline_cancels_what_runs_and_accepts_nothing() -> TestResult {
    let (mut server, cancel, pipeline) = open().await?;
    let running = execute(&pipeline, "running")?;
    sent(&mut server)?;
    pipeline.teardown_handle().run();
    server.cancel_requested()?;
    server.failed("57014")?;
    assert!(running.wait().await.is_err());
    assert!(execute(&pipeline, "late").is_err());
    pipeline.finish().await;
    assert_eq!(cancel.state.phase(), Phase::Idle);
    Ok(())
}

// the request may still be on its way, and would cancel whatever the connection runs next
#[tokio::test(flavor = "multi_thread")]
async fn a_cancel_that_fails_breaks_the_connection() -> TestResult {
    let (mut server, cancel, pipeline) = open().await?;
    let abandoned = execute(&pipeline, "slow")?;
    sent(&mut server)?;
    server.refuse_cancels()?;
    drop(abandoned);
    let finished = tokio::spawn(pipeline.finish());
    tokio::time::timeout(Duration::from_secs(20), cancel.state.wait_unclaimed()).await?;
    assert_eq!(cancel.state.phase(), Phase::Broken);
    server.failed("57014")?;
    assert!(finished.await?);
    assert_eq!(cancel.state.claim().err(), Some(CoreError::Broken));
    Ok(())
}

#[tokio::test(flavor = "multi_thread")]
async fn closing_the_connection_cancels_what_runs() -> TestResult {
    let (mut server, cancel, pipeline) = open().await?;
    let running = execute(&pipeline, "running")?;
    sent(&mut server)?;
    cancel.state.close();
    server.cancel_requested()?;
    server.failed("57014")?;
    assert_eq!(
        running.wait().await.err(),
        Some(Error::Core(CoreError::Closed))
    );
    assert_eq!(
        execute(&pipeline, "late").err(),
        Some(Error::Core(CoreError::Closed))
    );
    pipeline.finish().await;
    Ok(())
}
