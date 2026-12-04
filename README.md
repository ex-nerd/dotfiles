# Miscellaneous Scripts

This repository contains my personal assortment of shell configuration and
utility scripts that don't really make sense to put into a standalone package.
I've posted them here to share with friends, and just in case anyone else might
find them useful.

## Shell configuration

I primarily use zsh, but still occasionally need to access systems that only
have bash. The bash configuration files both mimic and depend on the zsh
configuration files.

Here is a very rough overview:

- `.zshrc`: standard environment and tool initialization
- `.zsh/`: additional configuration that I find more maintainable when kept
  separate from `.zshrc`
- `.zsh/functions/`: random utility functions, most of which should also work
  under `bash`
- various other dotfiles and config files (e.g. `starship.toml`) with my
  current/preferred settings

The `setup-env` script is used to symlink all of these shell configuration files
to localhost, and also includes commands to rsync everything to a remote host
that can't simply clone this repository.

## Utility Scripts

Pretty much everything else in this repo is some form of utility script written
in python or bash. Any documentation for these is in the scripts themselves.
There are a handful of shared python libraries in the `util/` directory.
