"""Round training scripts (Unsloth): Stage A continued pre-training and Stage B SFT.

They run on a GPU host (Colab, RunPod) and never touch the database. Heavy
libraries (unsloth, torch, transformers, trl, datasets, huggingface_hub) are
imported inside functions only, so CI imports these modules without a GPU stack.
The package also never imports ``episteme.config``: the GPU host installs
``requirements-r1.txt`` and puts ``src`` on ``PYTHONPATH`` instead of installing
the repository package (whose core pins conflict with Unsloth's).
"""
