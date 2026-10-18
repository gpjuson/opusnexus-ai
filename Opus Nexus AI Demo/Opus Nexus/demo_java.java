package com.temenos.t24.routine.helloworld;

import com.temenos.api.T24Context;
import com.temenos.api.T24Exception;
import com.temenos.api.data.T24IO;
import com.temenos.api.system.T24Routine;

/**
 * TAFJ L3 Java conversion of the Infobasic program HELLO.WORLD.
 * This routine prints a greeting message to the T24 output.
 */
public class HelloWorld extends T24Routine {

    /**
     * Executes the routine logic.
     *
     * @param t24Context The current T24 context, providing access to T24 services.
     * @param t24IO      The T24 I/O handler, used for performing input and output operations.
     * @throws T24Exception if any T24 specific error occurs during the execution of the routine.
     */
    @Override
    public void execute(T24Context t24Context, T24IO t24IO) throws T24Exception {
        try {
            // Equivalent to Infobasic: PRINT 'HELLO WORLD! HOW ARE YOU?'
            t24IO.println("HELLO WORLD! HOW ARE YOU?");
        } catch (T24Exception e) {
            // Catch any T24-specific exceptions and re-throw wrapped in a more informative message.
            // In a more complex routine, specific error handling or logging might be implemented here.
            throw new T24Exception("Error in HELLOWORLD routine: " + e.getMessage(), e);
        }
        // The Infobasic 'RETURN' statement is implicitly handled by the method completion.
    }
}
