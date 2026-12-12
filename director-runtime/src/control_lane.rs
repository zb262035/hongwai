use std::collections::VecDeque;
use std::sync::{Condvar, Mutex};
use std::time::Instant;
#[cfg(test)]
use std::time::Duration;

#[derive(Default)]
pub(super) struct Lane {
    queue: Mutex<VecDeque<String>>,
    changed: Condvar,
}
pub(super) struct Permit<'a>(&'a Lane);
impl Lane {
    #[cfg(test)]
    pub(super) fn enter(
        &self,
        id: &str,
        manual: bool,
        admission: impl Sized,
    ) -> Option<Permit<'_>> {
        self.enter_until(
            id,
            manual,
            admission,
            Instant::now() + Duration::from_millis(800),
        )
    }
    pub(super) fn enter_until(
        &self,
        id: &str,
        manual: bool,
        admission: impl Sized,
        deadline: Instant,
    ) -> Option<Permit<'_>> {
        let mut q = self.queue.lock().unwrap();
        // The head holds the permit through receipt completion.
        if q.len() >= 32 || (!manual && !q.is_empty()) {
            return None;
        }
        q.push_back(id.to_owned());
        drop(admission);
        loop {
            let now = Instant::now();
            if now >= deadline {
                q.retain(|x| x != id);
                self.changed.notify_all();
                return None;
            }
            if q.front().unwrap() == id {
                return Some(Permit(self));
            }
            q = self.changed.wait_timeout(q, deadline - now).unwrap().0;
        }
    }
}
impl Drop for Permit<'_> {
    fn drop(&mut self) {
        self.0.queue.lock().unwrap().pop_front();
        self.0.changed.notify_all();
    }
}
#[test]
fn manual_waiter_precedes_auto() {
    let lane = Lane::default();
    let held = lane.enter("first", false, ()).unwrap();
    std::thread::scope(|scope| {
        let next = scope.spawn(|| lane.enter("next", true, ()).unwrap());
        let limit = Instant::now() + Duration::from_millis(500);
        while lane.queue.lock().unwrap().len() != 2 {
            assert!(Instant::now() < limit);
            std::thread::yield_now();
        }
        drop(held);
        assert!(lane.enter("auto", false, ()).is_none());
        drop(next.join().unwrap());
        assert!(lane.enter("auto", false, ()).is_some());
    });
}
