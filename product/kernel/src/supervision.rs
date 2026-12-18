//! Synchronous, cancellable exchange. A private I/O thread owns both pipe
//! ends; the coordinator can interrupt even a blocked write or partial reply.
use crate::KernelError;
use std::io::{self, BufReader};
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, Sender};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

pub struct Process<I, O> {
    child: Child,
    input: Sender<Option<I>>,
    output: Receiver<io::Result<O>>,
    thread: Option<JoinHandle<()>>,
}

impl<I: Send + 'static, O: Send + 'static> Process<I, O> {
    pub fn spawn(
        mut cmd: Command,
        exchange: fn(&mut ChildStdin, &mut BufReader<ChildStdout>, I) -> io::Result<O>,
    ) -> Result<Self, KernelError> {
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
        }
        let mut child = cmd
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .map_err(|_| KernelError::WorkerStart)?;
        let mut writer = child.stdin.take().unwrap();
        let mut reader = BufReader::new(child.stdout.take().unwrap());
        let (input, rx) = mpsc::channel();
        let (tx, output) = mpsc::channel();
        let thread = thread::Builder::new()
            .name("opus-ipc".into())
            .spawn(move || {
                while let Ok(Some(message)) = rx.recv() {
                    let r = exchange(&mut writer, &mut reader, message);
                    let failed = r.is_err();
                    if tx.send(r).is_err() || failed {
                        break;
                    }
                }
            })
            .map_err(|_| {
                let _ = child.kill();
                let _ = child.wait();
                KernelError::WorkerStart
            })?;
        Ok(Self {
            child,
            input,
            output,
            thread: Some(thread),
        })
    }

    #[cfg(test)]
    pub(crate) fn terminate_test(&mut self) {
        self.child.kill().unwrap();
        self.child.wait().unwrap();
    }
    pub fn pid(&self) -> u32 {
        self.child.id()
    }

    /// The caller holds its scheduler slot through termination and reap.
    /// No implicit retry, even if a command was only partially written.
    pub fn call(
        &mut self,
        message: I,
        limit: Duration,
        cancel: impl Fn() -> bool,
    ) -> Result<O, KernelError> {
        let start = Instant::now();
        if cancel() {
            return Err(KernelError::Cancelled);
        }
        if self.input.send(Some(message)).is_err() {
            return Err(self.failed());
        }
        loop {
            let left = limit.saturating_sub(start.elapsed());
            if left.is_zero() || cancel() {
                let _ = self.child.kill();
                let _ = self.child.wait();
                return Err(if left.is_zero() {
                    KernelError::TimedOut
                } else {
                    KernelError::Cancelled
                });
            }
            match self.output.recv_timeout(left.min(Duration::from_millis(5))) {
                Ok(Ok(reply)) if start.elapsed() < limit => {
                    return if cancel() {
                        Err(KernelError::Cancelled)
                    } else {
                        Ok(reply)
                    };
                }
                Ok(Ok(_)) => return Err(KernelError::TimedOut),
                Err(RecvTimeoutError::Timeout) => continue,
                _ => return Err(self.failed()),
            }
        }
    }

    fn failed(&mut self) -> KernelError {
        // EOF can precede the OS exit notification. Never wait indefinitely
        // for a corrupt child that closed its output but is still running.
        let start = Instant::now();
        while start.elapsed() < Duration::from_millis(100) {
            if let Ok(Some(status)) = self.child.try_wait() {
                return KernelError::WorkerExited(status.code());
            }
            thread::sleep(Duration::from_millis(1));
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
        KernelError::WorkerProtocol
    }
}

impl<I, O> Drop for Process<I, O> {
    fn drop(&mut self) {
        let _ = self.input.send(None);
        let _ = self.child.kill();
        let _ = self.child.wait();
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}
