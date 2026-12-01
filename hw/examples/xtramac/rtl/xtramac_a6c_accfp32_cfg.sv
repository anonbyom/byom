// xtramac_format: design a's 6c pipeline, K tiles summed in the FP32 accumulator.
package xtramac_format;
    localparam int unsigned MUL_LAT    = 2;
    localparam int unsigned MID_STAGES = 1;
    localparam int unsigned ADD_LAT    = 3;
    localparam bit          ACC_OWN    = 1'b0;
    localparam bit          INT4_ONLY  = 1'b0;
endpackage : xtramac_format
