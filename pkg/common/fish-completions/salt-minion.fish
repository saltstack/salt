# salt-minion completion for fish shell
# See salt_common.fish in the same folder for the information

set -l salt_common (dirname (status filename))/salt_common.fish
if not functions -q __fish_salt_extract_minion; and test -f $salt_common
	source $salt_common
end
