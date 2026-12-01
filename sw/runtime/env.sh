RT=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export BYOM_HLO_OPT=${BYOM_HLO_OPT:-$RT/hlo-opt}
export PYTHONPATH=$RT/torchtpu
export TPU_LIBRARY_PATH=$(cd "$RT/../compiler" && pwd)/libbyom.so
