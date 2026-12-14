package se.laz.casual.example.front;

import jakarta.enterprise.context.ApplicationScoped;
import jakarta.inject.Inject;
import jakarta.transaction.SystemException;
import jakarta.transaction.TransactionManager;
import jakarta.transaction.Transactional;
import se.laz.casual.api.buffer.CasualBuffer;
import se.laz.casual.api.buffer.ServiceReturn;
import se.laz.casual.api.flags.AtmiFlags;
import se.laz.casual.api.flags.ErrorState;
import se.laz.casual.api.flags.Flag;
import se.laz.casual.connection.caller.CasualCaller;

import javax.sql.DataSource;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.SQLException;
import java.util.concurrent.atomic.AtomicInteger;

@ApplicationScoped
public class TransactionalCounterCall
{
    private final CasualCaller casualCaller;
    private final TransactionManager transactionManager;
    private final DataSource dataSource;
    private final AtomicInteger shardSequence = new AtomicInteger();

    @Inject
    public TransactionalCounterCall(CasualCaller casualCaller, TransactionManager transactionManager, DataSource dataSource)
    {
        this.casualCaller = casualCaller;
        this.transactionManager = transactionManager;
        this.dataSource = dataSource;
    }

    @Transactional(value = Transactional.TxType.REQUIRES_NEW, rollbackOn = Exception.class)
    public ServiceReturn<CasualBuffer> call(String serviceName, CasualBuffer buffer) throws SystemException
    {
        // Enlist the local H2 XA datasource alongside the Casual XA resource so Narayana executes
        // full two-phase commit (prepare -> commit/rollback) instead of 1PC optimization.
        incrementLocalCounter();
        ServiceReturn<CasualBuffer> result = casualCaller.tpcall(serviceName, buffer, Flag.of(AtmiFlags.NOFLAG));
        if (result.getErrorState() != ErrorState.OK)
        {
            transactionManager.setRollbackOnly();
        }
        return result;
    }

    private void incrementLocalCounter()
    {
        int shardId = Math.floorMod(shardSequence.getAndIncrement(), FrontDbInit.SHARD_COUNT) + 1;
        try (Connection conn = dataSource.getConnection();
             PreparedStatement update = conn.prepareStatement(
                     "UPDATE front_counter SET \"VALUE\" = \"VALUE\" + 1 WHERE id = ?"))
        {
            update.setInt(1, shardId);
            update.executeUpdate();
        }
        catch (SQLException e)
        {
            throw new IllegalStateException("Front counter update failed", e);
        }
    }
}
