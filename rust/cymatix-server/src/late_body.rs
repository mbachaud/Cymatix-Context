//! Answers given before the request was read.
//!
//! Whoever closes a connection with unread data in it resets it, and the
//! other side's system may then throw away the answer it has just received.
//! So what a handler left of the body is read before the answer goes out.

use std::pin::Pin;
use std::task::{Context, Poll};
use std::time::Duration;

use axum::body::{Body, BodyDataStream, Bytes, HttpBody};
use axum::extract::Request;
use axum::middleware::Next;
use axum::response::Response;
use futures_util::{Stream, StreamExt};
use tokio::sync::oneshot;

/// A larger body is not worth reading for a refusal.
const AT_MOST: usize = 256 * 1024;
const NO_LONGER_THAN: Duration = Duration::from_secs(2);

pub(crate) async fn read_the_rest(request: Request, next: Next) -> Response {
    if request.body().is_end_stream() {
        return next.run(request).await;
    }
    let (back, returned) = oneshot::channel();
    let request = request.map(|body| {
        Body::from_stream(Lent {
            body: Some(body.into_data_stream()),
            back: Some(back),
        })
    });
    let answer = next.run(request).await;
    // Still held by whoever answers while reading: nothing is left behind.
    let mut returned = returned;
    if let Ok(mut rest) = returned.try_recv() {
        let read = async {
            let mut size = 0;
            while let Some(Ok(part)) = rest.next().await {
                size += part.len();
                if size > AT_MOST {
                    break;
                }
            }
        };
        let _ = tokio::time::timeout(NO_LONGER_THAN, read).await;
    }
    answer
}

/// Comes back to its owner when dropped before its end.
struct Lent {
    body: Option<BodyDataStream>,
    back: Option<oneshot::Sender<BodyDataStream>>,
}

impl Stream for Lent {
    type Item = Result<Bytes, axum::Error>;

    fn poll_next(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        let Some(body) = &mut self.body else {
            return Poll::Ready(None);
        };
        let next = body.poll_next_unpin(cx);
        if matches!(next, Poll::Ready(None | Some(Err(_)))) {
            self.body = None;
        }
        next
    }
}

impl Drop for Lent {
    fn drop(&mut self) {
        if let (Some(body), Some(back)) = (self.body.take(), self.back.take()) {
            let _ = back.send(body);
        }
    }
}
