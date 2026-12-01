package nm_shape;
    localparam int unsigned N          = 8;
    localparam int unsigned M          = 8;
    localparam bit          FIXED      = 1'b1;
    localparam bit          PE_CASCADE = 1'b0;
endpackage : nm_shape

package bspline_format;
    localparam int unsigned G = 5;
    localparam int unsigned P = 3;
endpackage : bspline_format
