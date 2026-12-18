#![forbid(unsafe_code)]
fn main() -> std::io::Result<()> {
    opus_kernel::worker_main()
}
