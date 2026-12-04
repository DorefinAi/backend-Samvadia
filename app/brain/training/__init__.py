"""The brain's training leg: build_dataset -> train_qwen_lora -> evaluate_adapter (run with brain_ops/weekly_retrain.sh).
Nothing here runs in the API or the worker; the scripts run in WSL on the GPU machine, and in tests against a mock
llama-server only."""
