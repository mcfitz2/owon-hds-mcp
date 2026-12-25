{ pkgs ? import <nixpkgs> {} }:
pkgs.mkShell {
  packages = [ (pkgs.python3.withPackages (p: [ p.pyserial p.mcp p.numpy p.matplotlib ])) ];
}
