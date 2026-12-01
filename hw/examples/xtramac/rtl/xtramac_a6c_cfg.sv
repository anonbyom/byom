// xtramac_format: design a's 6c pipeline, K tiles summed with bf16_add.
package xtramac_format;
    localparam int unsigned MUL_LAT    = 2;
    localparam int unsigned MID_STAGES = 1;
    localparam int unsigned ADD_LAT    = 3;
    localparam bit          ACC_OWN    = 1'b1;
    localparam bit          INT4_ONLY  = 1'b0;
endpackage : xtramac_format
